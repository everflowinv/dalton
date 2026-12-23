"""Server-side security guards for computer CLI (``la`` / ``lac1.*``) tokens.

Step 1 scope (``docs/dalton/design/computer-cli.md`` §3.2, §4):
- Single capability check ``is_computer_cli_enabled()`` backed by
  ``CapabilityId.COMPUTER_CLI`` (defaults off in both profiles during step 1).
- In-place expiry SQL helpers (preserving ``attempted_at`` and keeping rows so
  ``claim_due`` can re-mint after a cross-user run finishes).
- Strict pre-sandbox revocation for cross-user turns and cross-user subagent runs
  (only executes when ``COMPUTER_CLI`` is enabled).
- Post-mint cross-user check in ``cli_tokens.keep()`` expiring only the freshly
  minted digest (whether still in ``token_sha256`` or concurrently rotated into
  ``prev_token_sha256``) without writing to the sandbox.
- Shared single-source-of-truth predicates for §4.1 read boundaries (single-target
  routes, automation detail/history, ``last_execution``, and all five list
  endpoints, pre-pagination and pre-count).
- Shared §4.2 hand-off, automation target, and channel-bound send guards using
  only the request's own ``CliCall`` and any stored automation target.
- Readable Chinese 401 message on the ``Refused`` slow path when a colleague run
  is active on the computer.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from psycopg.rows import tuple_row

from src.dalton.capabilities import CapabilityId, has_capability
from src.dalton.colleague_outbound_guard import (
    computer_has_active_cross_user_run,
    is_run_outbound_blocked,
)
from src.dalton.services.personal_integration_guard import (
    PERSONAL_THREAD_DISPATCH_REFUSAL,
    check_personal_thread_dispatch_allowed,
)
from src.server.contracts.automation_keys import SAVED_FROM_THREAD_KEY
from src.server.database.pool import get_db_connection
from src.server.database.shared_workspaces import is_holder
from src.server.utils.pg_sanitize import normalize_uuid

if TYPE_CHECKING:
    from fastapi import Request

    from src.server.dependencies.principal import Principal

logger = logging.getLogger(__name__)

DEFAULT_INVALID_COMPUTER_TOKEN_MESSAGE = "Invalid or expired computer token"
COLLEAGUE_ACTIVE_TOKEN_PAUSED_MESSAGE = (
    "当前电脑有同事任务正在运行，电脑命令行令牌已暂时停用；"
    "请等待同事任务结束后再试（结束后将由下次回合或约 5 分钟巡检自动恢复）。"
)
CHANNEL_BOUND_CLI_SEND_REFUSAL = (
    "不能通过电脑命令行向绑定了外部渠道的对话发送消息"
)
OUTBOUND_BLOCKED_CLI_DISPATCH_REFUSAL = (
    "当前同事回合已禁用外发，不能通过电脑命令行发起、重试或恢复跨会话任务"
)

# Shared in-place expiry SET preserving ``attempted_at`` and keeping row for ``claim_due``.
_EXPIRE_IN_PLACE_SET = (
    "expires_at = 'epoch', updated_at = 'epoch', "
    "prev_token_sha256 = NULL, prev_expires_at = NULL, held_by = NULL"
)


def is_computer_cli_enabled() -> bool:
    """Return True iff ``CapabilityId.COMPUTER_CLI`` is enabled in this deployment."""
    return has_capability(CapabilityId.COMPUTER_CLI)


def is_turn_cli_available(
    *,
    user_id: str | None,
    workspace_owner_id: str | None,
    is_shared: bool = False,
) -> bool:
    """Return True iff the computer CLI (``la``) is available in this turn.

    True only when ``CapabilityId.COMPUTER_CLI`` is enabled, the workspace is
    not an organization-shared workspace (holder tokens are refused outside
    Drive), the actor is the workspace owner, and the actor is not
    ``system:dalton-company``.
    """
    if is_shared or not is_computer_cli_enabled():
        return False
    sender = str(user_id or "").strip()
    owner = str(workspace_owner_id or "").strip()
    if not sender or not owner or sender != owner:
        return False
    from src.dalton.company_identity import is_company_system_user

    return not is_company_system_user(sender)


def declares_requires_turn_cli(declared: Mapping[str, Any]) -> bool:
    """Return True iff a skill override entry declares ``requires_turn_cli``."""
    return bool(declared.get("requires_turn_cli"))


# ---------------------------------------------------------------------------
# §3.2 In-place expiry SQL, cross-user launch revocation & post-mint race guard
# ---------------------------------------------------------------------------


async def expire_in_place(computer_id: str) -> None:
    """Expire both slots in place without deleting the row or resetting ``attempted_at``."""
    async with get_db_connection() as conn:
        await conn.execute(
            f"UPDATE computer_cli_tokens SET {_EXPIRE_IN_PLACE_SET} WHERE computer_id = %s",
            (computer_id,),
        )


async def expire_if_digest(computer_id: str, token_digest: bytes) -> None:
    """Expire only the slot holding ``token_digest`` (current or rotated ``prev_*``).

    Preserves ``attempted_at``, keeps the row for ``claim_due``, and leaves a
    newer owner token in the current slot untouched when ``token_digest`` has
    already been rotated into ``prev_token_sha256``.
    """
    async with get_db_connection() as conn:
        await conn.execute(
            """
            UPDATE computer_cli_tokens
               SET expires_at = CASE WHEN token_sha256 = %(digest)s THEN 'epoch' ELSE expires_at END,
                   updated_at = CASE WHEN token_sha256 = %(digest)s THEN 'epoch' ELSE updated_at END,
                   held_by = CASE WHEN token_sha256 = %(digest)s THEN NULL ELSE held_by END,
                   prev_token_sha256 = CASE
                       WHEN token_sha256 = %(digest)s OR prev_token_sha256 = %(digest)s THEN NULL
                       ELSE prev_token_sha256
                   END,
                   prev_expires_at = CASE
                       WHEN token_sha256 = %(digest)s OR prev_token_sha256 = %(digest)s THEN NULL
                       ELSE prev_expires_at
                   END
             WHERE computer_id = %(computer_id)s
               AND (token_sha256 = %(digest)s OR prev_token_sha256 = %(digest)s)
            """,
            {"computer_id": computer_id, "digest": token_digest},
        )


async def _revoke_computer_cli_in_place(computer_id: str) -> None:
    """In-place expire both token slots and confirm Redis mirror drop.

    Raises on DB error or ``RevocationPending`` so callers refuse sandbox entry.
    """
    from src.server.auth import computer_token_core
    from src.server.services import cli_tokens

    cid = str(computer_id).strip()
    if not cid:
        raise RuntimeError("Missing computer_id for cross-user CLI token revocation")
    await computer_token_core.revoke(
        cli_tokens.KIND,
        cid,
        lambda: expire_in_place(cid),
    )


async def revoke_for_colleague_turn(
    *,
    workspace_id: str | None,
    is_colleague_turn: bool,
) -> None:
    """Revoke the target computer's CLI token after ``begin_run`` and before ``acquire_session``.

    No-op unless ``COMPUTER_CLI`` is enabled and ``is_colleague_turn`` is True.
    Fails closed (raises) if the target computer cannot be resolved or revocation
    cannot be confirmed.
    """
    if not is_colleague_turn or not is_computer_cli_enabled():
        return
    ws_id = normalize_uuid(str(workspace_id or "").strip())
    if ws_id is None:
        raise RuntimeError("Missing workspace_id for cross-user turn CLI token revocation")
    from src.server.database.workspace import get_workspace

    workspace = await get_workspace(ws_id)
    computer_id = (workspace or {}).get("computer_id")
    if not computer_id:
        raise RuntimeError(
            f"Cannot determine computer_id for cross-user turn workspace {ws_id}"
        )
    await _revoke_computer_cli_in_place(str(computer_id))


async def revoke_for_subagent_run(
    *,
    thread_id: str,
    run_row: Mapping[str, Any],
) -> None:
    """Revoke the workspace computer's CLI token after ``start_task_run`` and before sandbox entry.

    No-op unless ``COMPUTER_CLI`` is enabled and the subagent run is cross-user
    (non-holder workspace where ``run_row.user_id != workspace.user_id``).
    Fails closed (raises) if revocation cannot be confirmed.
    """
    if not is_computer_cli_enabled():
        return
    run_user_id = str(run_row.get("user_id") or "").strip()
    tid = normalize_uuid(str(thread_id or "").strip())
    if not run_user_id or tid is None:
        return
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=tuple_row) as cur:
            await cur.execute(
                """
                SELECT w.user_id, w.computer_id
                FROM conversation_threads t
                JOIN workspaces w ON w.workspace_id = t.workspace_id
                WHERE t.conversation_thread_id = %s::uuid
                """,
                (tid,),
            )
            row = await cur.fetchone()
    if not row:
        raise RuntimeError(f"Thread {tid} not found for subagent CLI token revocation")
    owner_id = str(row[0] or "").strip()
    computer_id = str(row[1] or "").strip() if row[1] else ""
    if not owner_id or is_holder(owner_id) or run_user_id == owner_id:
        return
    if not computer_id:
        raise RuntimeError(
            f"Cannot determine computer_id for cross-user subagent thread {tid}"
        )
    await _revoke_computer_cli_in_place(computer_id)


async def revoke_or_reject_subagent_run(
    coordinator: Any,
    *,
    thread_id: str,
    task_run_id: str,
    run_row: Mapping[str, Any],
) -> None:
    """Revoke computer CLI token for a cross-user subagent run; on failure settle row as error and reject."""
    from src.server.database.runs import subagent_runs as sr_db
    from src.server.services.subagent_run_coordinator import TaskRunRejected

    try:
        await revoke_for_subagent_run(thread_id=thread_id, run_row=run_row)
    except Exception as exc:
        try:
            await sr_db.finalize_task_run_idempotent(
                task_run_id=task_run_id,
                status="error",
                failure={
                    "error": f"computer CLI token revocation failed: {exc}",
                    "error_type": "cli_token_revocation_failed",
                },
                final_checkpoint_id=None,
            )
        except Exception:
            logger.warning(
                "[computer_cli_guard] could not settle run %s after cli_token_revocation_failed; scanner will reap it",
                task_run_id,
                exc_info=True,
            )
        else:
            await coordinator._mark_delivered_quietly(task_run_id)
        raise TaskRunRejected("computer CLI token revocation failed") from exc


async def abort_mint_if_cross_user_run(
    *,
    computer_id: str,
    owner_user_id: str,
    token: str,
) -> bool:
    """Post-mint guard for ``cli_tokens.keep()``.

    When ``COMPUTER_CLI`` is enabled, checks once whether a cross-user run is
    active on ``computer_id`` (failing closed on DB errors). If active, expires
    only the freshly minted digest in-place and drops the Redis mirror, then
    returns True so ``keep()`` skips writing the token to the sandbox.
    """
    if not is_computer_cli_enabled():
        return False
    try:
        active = await computer_has_active_cross_user_run(computer_id, owner_user_id)
    except Exception as exc:
        logger.warning(
            "[computer_cli_guard] Cross-user check failed for computer %s; aborting mint: %s",
            computer_id,
            type(exc).__name__,
        )
        active = True
    if not active:
        return False

    from src.server.auth import computer_token_core
    from src.server.services import cli_tokens

    try:
        _, token_digest = computer_token_core.parse(token, cli_tokens.PREFIX)
        await computer_token_core.revoke(
            cli_tokens.KIND,
            computer_id,
            lambda: expire_if_digest(computer_id, token_digest),
        )
    except Exception as exc:
        logger.warning(
            "[computer_cli_guard] Failed expiring aborted mint for computer %s (%s)",
            computer_id,
            type(exc).__name__,
        )
    return True


async def computer_token_refused_detail(token: str) -> str:
    """Return the 401 message for a refused computer token.

    On the ``Refused`` slow path (zero overhead on normal requests), checks
    whether a cross-user run is currently active on the computer and returns a
    Chinese pause/recovery hint when so.
    """
    if not is_computer_cli_enabled():
        return DEFAULT_INVALID_COMPUTER_TOKEN_MESSAGE
    from src.server.auth import computer_token_core
    from src.server.database.computer import get_computer
    from src.server.services import cli_tokens

    try:
        computer_id, _ = computer_token_core.parse(token, cli_tokens.PREFIX)
        comp = await get_computer(computer_id)
        owner_id = str((comp or {}).get("user_id") or "").strip()
        if owner_id and await computer_has_active_cross_user_run(
            computer_id, owner_id, fail_closed=False
        ):
            return COLLEAGUE_ACTIVE_TOKEN_PAUSED_MESSAGE
    except Exception:
        pass
    return DEFAULT_INVALID_COMPUTER_TOKEN_MESSAGE


# ---------------------------------------------------------------------------
# §4.1 Read boundary: single source of truth for routes & 5 list endpoints
# ---------------------------------------------------------------------------


def computer_token_thread_sql(
    thread_alias: str,
    workspace_alias: str,
    caller_param: str,
) -> str:
    """SQL predicate restricting computer-token reads to own, non-personal threads.

    Excludes:
    - threads in colleague workspaces (``workspace.user_id <> caller``)
    - colleague-opened threads (``COALESCE(thread.user_id, workspace.user_id) <> caller``)
    - threads carrying ``has_personal_integration_data = TRUE`` (no same-thread exception).
    """
    t = thread_alias
    w = workspace_alias
    return (
        f"(NOT COALESCE({t}.has_personal_integration_data, FALSE)"
        f" AND {w}.user_id = {caller_param}"
        f" AND COALESCE({t}.user_id, {w}.user_id) = {caller_param})"
    )


def computer_token_workspace_thread_sql(
    thread_alias: str,
    caller_param: str,
) -> str:
    """SQL predicate for queries over ``conversation_threads`` without a ``workspaces`` join."""
    t = thread_alias
    inner = computer_token_thread_sql(t, "w_ct", caller_param)
    return (
        f"EXISTS (SELECT 1 FROM workspaces w_ct"
        f" WHERE w_ct.workspace_id = {t}.workspace_id AND {inner})"
    )


def computer_token_automation_sql(
    automation_alias: str,
    caller_param: str,
) -> str:
    """Exclude automations linked to a foreign workspace or personal/colleague thread.

    Checks both ``conversation_thread_id`` and ``metadata->>'saved_from_thread_id'``
    against the single ``computer_token_thread_sql`` rule.
    """
    a = automation_alias
    allowed_thread = computer_token_thread_sql("st_ct", "sw_ct", caller_param)
    return (
        f"(({a}.workspace_id IS NULL OR NOT EXISTS ("
        f"   SELECT 1 FROM workspaces aw_ct"
        f"   WHERE aw_ct.workspace_id = {a}.workspace_id"
        f"     AND aw_ct.user_id <> {caller_param}"
        f" ))"
        f" AND NOT EXISTS ("
        f"   SELECT 1 FROM conversation_threads st_ct"
        f"   JOIN workspaces sw_ct ON sw_ct.workspace_id = st_ct.workspace_id"
        f"   WHERE (st_ct.conversation_thread_id = {a}.conversation_thread_id"
        f"          OR st_ct.conversation_thread_id::text = {a}.metadata->>'{SAVED_FROM_THREAD_KEY}')"
        f"     AND NOT {allowed_thread}"
        f" ))"
    )


def computer_token_execution_thread_sql(
    exec_alias: str,
    caller_param: str,
) -> str:
    """Exclude executions whose run thread violates computer-token limits."""
    e = exec_alias
    allowed_thread = computer_token_thread_sql("et_ct", "ew_ct", caller_param)
    return (
        f"({e}.conversation_thread_id IS NULL OR NOT EXISTS ("
        f"   SELECT 1 FROM conversation_threads et_ct"
        f"   JOIN workspaces ew_ct ON ew_ct.workspace_id = et_ct.workspace_id"
        f"   WHERE et_ct.conversation_thread_id = {e}.conversation_thread_id"
        f"     AND NOT {allowed_thread}"
        f" ))"
    )


def last_run_filter_sql(exec_alias: str, outer: str, for_computer_token: bool) -> str:
    """``AND`` clause for a ``last_execution`` probe; empty for a person's session."""
    if not for_computer_token:
        return ""
    return f" AND {computer_token_execution_thread_sql(exec_alias, f'{outer}.user_id')}"


def write_response_for(principal: Principal, response: Any) -> Any:
    """Drop ``last_execution`` from a computer's write reply: writes read it user-wide."""
    if principal.computer_id is not None and getattr(response, "last_execution", None) is not None:
        response.last_execution = None
    return response


async def automation_visible_to_computer(
    automation_id: str,
    user_id: str,
    *,
    conn: Any = None,
) -> bool:
    """Return True iff ``automation_id`` satisfies ``computer_token_automation_sql`` for ``user_id``."""
    aid = normalize_uuid(str(automation_id or "").strip())
    if aid is None:
        return False
    pred = computer_token_automation_sql("a", "%s")
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=tuple_row) as cur:
            await cur.execute(
                f"""
                SELECT EXISTS (
                    SELECT 1 FROM automations a
                    WHERE a.automation_id = %s::uuid
                      AND a.user_id = %s
                      AND {pred}
                )
                """,
                (aid, user_id, user_id, user_id, user_id),
            )
            row = await cur.fetchone()
            return bool(row and row[0])


async def enforce_computer_token_boundary(
    user_id: str,
    *,
    workspace_id: str | None = None,
    thread_id: str | None = None,
    conn: Any = None,
) -> None:
    """Reject (404) computer-token access to colleague workspaces/threads or personal-integration threads.

    Reuses ``computer_token_thread_sql`` directly in SQL (never exempts a
    matching ``CliCall.thread_id``). Leaves upstream holder workspaces to
    ``_refuse_shared`` and non-existent IDs to the route's own 404.
    """
    tid = normalize_uuid(str(thread_id or "").strip()) if thread_id else None
    wid = normalize_uuid(str(workspace_id or "").strip()) if workspace_id else None
    if tid is None and wid is None:
        return
    thread_allowed_sql = computer_token_thread_sql("t", "w", "%s")
    async with get_db_connection(conn) as conn:
        async with conn.cursor(row_factory=tuple_row) as cur:
            if tid is not None:
                await cur.execute(
                    f"""
                    SELECT w.user_id, {thread_allowed_sql}
                    FROM conversation_threads t
                    JOIN workspaces w ON w.workspace_id = t.workspace_id
                    WHERE t.conversation_thread_id = %s::uuid
                    """,
                    (user_id, user_id, tid),
                )
                row = await cur.fetchone()
                if row is not None:
                    ws_owner = str(row[0] or "")
                    allowed = bool(row[1])
                    if not is_holder(ws_owner) and not allowed:
                        raise HTTPException(status_code=404, detail="Thread not found")
            if wid is not None:
                await cur.execute(
                    "SELECT user_id FROM workspaces WHERE workspace_id = %s::uuid",
                    (wid,),
                )
                row = await cur.fetchone()
                if row is not None:
                    ws_owner = str(row[0] or "")
                    if not is_holder(ws_owner) and ws_owner != user_id:
                        raise HTTPException(status_code=404, detail="Workspace not found")


async def enforce_computer_token_limits(
    request: Request,
    principal: Principal,
) -> None:
    """Adapter for ``principal._computer_limits`` checking path and query IDs."""
    if principal.computer_id is None:
        return
    params = request.path_params
    query = request.query_params
    workspace_id = params.get("workspace_id") or query.get("workspace_id")
    thread_id = params.get("thread_id") or query.get("thread_id")
    await enforce_computer_token_boundary(
        principal.user_id,
        workspace_id=workspace_id,
        thread_id=thread_id,
    )


# ---------------------------------------------------------------------------
# §4.2 Hand-off, automation target, and channel-bound send boundaries
# ---------------------------------------------------------------------------


async def _enforce_stored_automation_targets(
    user_id: str,
    automation_id: str,
) -> None:
    """Check an existing automation's stored workspace, pinned thread, and saved_from thread."""
    aid = normalize_uuid(str(automation_id or "").strip())
    if aid is None:
        return
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=tuple_row) as cur:
            await cur.execute(
                """
                SELECT workspace_id,
                       conversation_thread_id,
                       metadata->>%s
                FROM automations
                WHERE automation_id = %s::uuid
                  AND user_id = %s
                """,
                (SAVED_FROM_THREAD_KEY, aid, user_id),
            )
            row = await cur.fetchone()
    if row is None:
        return
    stored_ws = str(row[0]) if row[0] else None
    stored_tid = str(row[1]) if row[1] else None
    saved_from_tid = str(row[2]) if row[2] else None
    if stored_ws or stored_tid:
        await enforce_computer_token_boundary(
            user_id,
            workspace_id=stored_ws,
            thread_id=stored_tid,
        )
    if saved_from_tid:
        await enforce_computer_token_boundary(
            user_id,
            thread_id=saved_from_tid,
        )


async def enforce_computer_dispatch_guards(
    request: Request | None,
    principal: Principal,
    *,
    automation_id: str | None = None,
    target_workspace_id: str | None = None,
    target_thread_id: str | None = None,
    check_channel_bound: bool = False,
) -> None:
    """Enforce §4.2 hand-off, target boundary, and channel-bound guards for a computer token.

    Inspects ONLY the request's own ``CliCall`` (never scans sibling turns on
    the same computer), plus request-body and stored automation targets when
    supplied. Raises HTTP 403/404 on violation.
    """
    if principal.computer_id is None:
        return
    from src.server.dependencies.principal import computer_call

    call = computer_call(request.scope) if request is not None else None
    if call is not None:
        if call.run_id:
            cfg = {
                "configurable": {
                    "run_id": call.run_id,
                    "user_id": principal.user_id,
                }
            }
            if await is_run_outbound_blocked(cfg):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "type": "colleague_outbound_blocked",
                        "message": OUTBOUND_BLOCKED_CLI_DISPATCH_REFUSAL,
                    },
                )
        if call.thread_id:
            allowed, reason = await check_personal_thread_dispatch_allowed(
                source_thread_id=call.thread_id,
                caller_user_id=principal.user_id,
                target_workspace_id=str(target_workspace_id) if target_workspace_id else None,
                target_thread_id=str(target_thread_id) if target_thread_id else None,
            )
            if not allowed:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "type": "personal_thread_dispatch_forbidden",
                        "message": reason or PERSONAL_THREAD_DISPATCH_REFUSAL,
                    },
                )
    if target_workspace_id or target_thread_id:
        await enforce_computer_token_boundary(
            principal.user_id,
            workspace_id=str(target_workspace_id) if target_workspace_id else None,
            thread_id=str(target_thread_id) if target_thread_id else None,
        )
    if automation_id is not None:
        await _enforce_stored_automation_targets(principal.user_id, str(automation_id))
    if check_channel_bound and target_thread_id:
        from src.dalton.automations.stop_notice_guard import is_channel_bound

        if await is_channel_bound(str(target_thread_id)):
            raise HTTPException(
                status_code=403,
                detail={
                    "type": "channel_bound",
                    "message": CHANNEL_BOUND_CLI_SEND_REFUSAL,
                },
            )
