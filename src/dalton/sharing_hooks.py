"""Thin route/query adapters separating multiuser auth guards from colleague sharing.

All upstream ``DALTON-HOOK`` call sites delegate here so upstream files stay
at 1-3 lines while keeping ``src/dalton/sharing.py`` from growing further.
Functions are called through their owning modules so definition-site patches
stay effective (same convention as ``auth_api.require_thread_owner``).
Only add helpers here in the same step as their first production caller.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from fastapi import HTTPException

from src.dalton import settings as dalton_settings
from src.dalton import sharing as dalton_sharing
from src.server.database import conversation as conv_db
from src.server.database.home_workspace import (
    is_home_id,
    is_home_stand_in_id,
    is_home_stand_in_row,
)
from src.server.database.shared_workspaces import is_holder
from src.server.services import account, membership
from src.server.services.shared_workspaces.access import Access, NoAccess
from src.server.utils import api as auth_api


async def checks_thread_senders(
    source: Any,
    *,
    conn: Any = None,
) -> bool:
    """Single entry point deciding whether a thread checks per-turn senders.

    Accepts a thread auth ``meta`` mapping, a ``ThreadRows`` replay object, or
    ``None``. Returns ``True`` for upstream holder workspaces, cross-owner
    colleague threads, and Dalton internal/admin non-holder, non-company,
    non-Home/stand-in/former_home workspaces (independent of current sharing
    state and ``CapabilityId.COLLEAGUE_SHARING``).
    """
    if source is None:
        return False
    if isinstance(source, Mapping):
        owner_id = source.get("user_id") or source.get("owner_id")
        ws_owner = source.get("workspace_owner_id")
        ws_id = source.get("workspace_id")
        ws_cfg = source.get("workspace_config")
        ws_status = source.get("workspace_status")
    else:
        owner_id = getattr(source, "owner_id", None)
        ws_owner = getattr(source, "workspace_owner_id", None)
        thread = getattr(source, "thread", None)
        if isinstance(thread, Mapping):
            ws_id = thread.get("workspace_id")
            ws_cfg = thread.get("workspace_config")
            ws_status = thread.get("workspace_status")
        else:
            ws_id = ws_cfg = ws_status = None

    if is_holder(owner_id) or (ws_owner and is_holder(ws_owner)):
        return True
    if ws_owner is not None and owner_id is not None and str(ws_owner) != str(owner_id):
        return True
    if not dalton_settings.is_dalton_multiuser_auth_enabled():
        return False

    oid = str(ws_owner or owner_id or "").strip()
    if not oid:
        return False
    from src.dalton.company_identity import is_company_system_user

    if is_company_system_user(oid):
        return False
    if str(ws_status or "") == "unbound":
        return False
    if isinstance(ws_cfg, Mapping) and (
        is_home_stand_in_row({"config": ws_cfg})
        or dalton_sharing.is_former_home_row({"config": ws_cfg})
    ):
        return False
    if ws_id is not None:
        wid = str(ws_id).strip()
        if wid and (is_home_id(oid, wid) or is_home_stand_in_id(oid, wid)):
            return False

    from src.dalton.access_tiers import classify_owner_tier, is_internal_tier

    return is_internal_tier(await classify_owner_tier(oid, conn=conn))


async def thread_has_other_senders(
    thread_id: str | None,
    *,
    workspace_owner_id: str | None = None,
    sender_id: str | None = None,
    conn: Any = None,
) -> bool:
    """Return True iff someone other than the workspace owner has participated.

    Compares ``conversation_responses.user_id`` against ``workspaces.user_id``
    (never ``conversation_threads.created_by``, which is NULL on Dalton threads
    and would cause upstream ``OTHERS_SENT_SQL`` to misclassify solo threads).
    Shared by Step 2a (exact single-sender API parity) and Step 2b (permanent
    removal of personal memory once a colleague has spoken).
    """
    if (
        sender_id is not None
        and workspace_owner_id is not None
        and str(sender_id) != str(workspace_owner_id)
    ):
        return True
    cleaned_tid = str(thread_id or "").strip()
    if not cleaned_tid:
        return False
    from psycopg.rows import dict_row

    from src.server.database import pool

    async with pool.get_db_connection(conn) as owned_conn:
        async with owned_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM conversation_responses r
                    JOIN conversation_threads t
                      ON t.conversation_thread_id = r.conversation_thread_id
                    JOIN workspaces w
                      ON w.workspace_id = t.workspace_id
                    WHERE r.conversation_thread_id = %s::uuid
                      AND r.user_id IS NOT NULL
                      AND r.user_id IS DISTINCT FROM w.user_id
                    UNION ALL
                    SELECT 1
                    FROM conversation_threads tgt
                    JOIN workspaces w
                      ON w.workspace_id = tgt.workspace_id
                    JOIN LATERAL jsonb_array_elements(
                        CASE
                            WHEN jsonb_typeof(tgt.metadata->'fork'->'borrow'->'ancestors') = 'array'
                            THEN tgt.metadata->'fork'->'borrow'->'ancestors'
                            ELSE '[]'::jsonb
                        END
                    ) AS seg ON TRUE
                    JOIN conversation_responses r
                      ON r.conversation_thread_id = NULLIF(seg->>'thread_id', '')::uuid
                     AND r.turn_index BETWEEN (seg->>'first_turn')::int AND (seg->>'through_turn')::int
                    WHERE tgt.conversation_thread_id = %s::uuid
                      AND r.user_id IS NOT NULL
                      AND r.user_id IS DISTINCT FROM w.user_id
                ) AS others_sent
                """,
                (cleaned_tid, cleaned_tid),
            )
            row = await cur.fetchone()
    return bool(row and row["others_sent"])


async def should_name_turn_senders(
    thread_id: str | None,
    source: Any,
    *,
    conn: Any = None,
) -> bool:
    """Whether replay / status should attach per-turn sender tags for ``thread_id``."""
    if source is None:
        return False
    if isinstance(source, Mapping):
        owner_id = source.get("user_id") or source.get("owner_id")
        ws_owner = source.get("workspace_owner_id")
    else:
        owner_id = getattr(source, "owner_id", None)
        ws_owner = getattr(source, "workspace_owner_id", None)
    if is_holder(owner_id) or (ws_owner and is_holder(ws_owner)):
        return True
    if not await checks_thread_senders(source, conn=conn):
        return False
    return await thread_has_other_senders(
        thread_id, workspace_owner_id=str(ws_owner) if ws_owner else None, conn=conn
    )


async def should_filter_reports_by_sender(thread_id: str | None) -> bool:
    """Whether pending report-back claiming must match the active turn's sender."""
    if not thread_id:
        return False
    if not dalton_settings.is_dalton_multiuser_auth_enabled():
        return False
    return await should_name_turn_senders(
        thread_id, await conv_db.get_thread_auth_meta(str(thread_id))
    )


def is_thread_model_owner(route: Any, user_id: str | None) -> bool:
    """Whether ``user_id`` owns the workspace whose thread model may be cleared."""
    if not user_id:
        return False
    owner_id = getattr(route, "owner_id", None) if route is not None else None
    return not (owner_id and str(owner_id) != str(user_id))


def report_sender_filter_sql(run_param: str) -> str:
    """Single SQL predicate matching a pending report's owner to ``run_param``'s sender.

    Covers payload ``user_id``, originating run ``conversation_responses.user_id``,
    and background command rows (``command_report_back`` / ``command_notice`` have
    ``run_id = NULL`` and no ``payload.user_id`` — resolved via ``command_runs``).
    """
    return (
        " AND COALESCE("
        "NULLIF(payload->>'user_id', ''),"
        " (SELECT sr.user_id FROM conversation_responses sr"
        " WHERE sr.conversation_response_id = hook_outbox.run_id),"
        " (SELECT cr.user_id FROM command_runs cr"
        " WHERE cr.command_id = hook_outbox.payload->>'command_id')"
        ") = (SELECT ar.user_id FROM conversation_responses ar"
        f" WHERE ar.conversation_response_id = {run_param})"
    )


async def check_turn_sender_guards(
    thread_id: str | None,
    request: Any,
    user_id: str,
    thread_meta: Mapping[str, Any] | None,
    *,
    refuse_turns_fn: Callable[..., Awaitable[None]],
    refuse_retry_fn: Callable[..., Awaitable[None]],
) -> tuple[bool, dict[str, str | None]]:
    """Run multi-sender turn and direct-checkpoint-resume checks in one call.

    Returns ``(checks_senders, checkpoint_owners)``: the run each checkpoint
    resolved here belongs to, so callers do not read it twice.
    """
    checks = await checks_thread_senders(thread_meta)
    if not checks or not thread_id:
        return checks, {}
    from src.server.handlers.checkpoint_handler import (
        first_turn_replaced,
        resolve_checkpoint_resume_run_id,
    )

    await refuse_turns_fn(
        thread_id,
        request,
        user_id,
        replaced=await first_turn_replaced(thread_id, request),
        # A member who never answers, or can no longer, must not hold the
        # owner's own thread: the owner's next message ends the pause.
        may_end_pause=(thread_meta or {}).get("workspace_owner_id") == user_id,
    )
    checkpoint_owners: dict[str, str | None] = {}
    if (
        bool(request.checkpoint_id)
        and not request.messages
        and request.fork_from_turn is None
        and not request.hitl_response
    ):
        cp_run_id = await resolve_checkpoint_resume_run_id(
            thread_id, request.checkpoint_id
        )
        checkpoint_owners[request.checkpoint_id] = cp_run_id
        if cp_run_id:
            await refuse_retry_fn(cp_run_id, user_id)
    return True, checkpoint_owners


async def turn_identity_flags(
    thread_id: str | None,
    thread_meta: Mapping[str, Any] | None,
    *,
    user_id: str,
    ws_owner_id: str,
    workspace_id: str | None,
    workspace: Mapping[str, Any] | None,
    thread_checks_senders: bool | None = None,
) -> tuple[bool, bool]:
    """Return ``(multi_sender_checks, has_other_senders)`` for ``TurnIdentity.of``."""
    if thread_checks_senders is not None and thread_meta is not None:
        checks = thread_checks_senders
    else:
        source = thread_meta or {
            "user_id": user_id,
            "workspace_owner_id": ws_owner_id,
            "workspace_id": workspace_id,
            "workspace_config": workspace.get("config") if workspace else None,
            "workspace_status": workspace.get("status") if workspace else None,
        }
        checks = await checks_thread_senders(source)
    if not checks:
        return False, False
    if thread_meta is None:
        return True, str(user_id) != str(ws_owner_id)
    other = await thread_has_other_senders(
        thread_id, workspace_owner_id=ws_owner_id, sender_id=user_id
    )
    return True, other


async def thread_turn_identity(
    thread_id: str,
    thread_meta: Mapping[str, Any],
    *,
    user_id: str,
    owner_id: str,
    carried: str | None = None,
) -> Any:
    """Who a run outside a posted message acts as, with the thread's other senders counted."""
    from src.server.services.shared_workspaces.turn import TurnIdentity

    checks, others = await turn_identity_flags(
        thread_id,
        thread_meta,
        user_id=user_id,
        ws_owner_id=owner_id,
        workspace_id=str(thread_meta.get("workspace_id") or "") or None,
        workspace=None,
    )
    return await TurnIdentity.of(
        user_id, owner_id, carried=carried, meta=thread_meta, multi_sender=checks, has_other_senders=others
    )


async def should_disclose_duplicate_run(
    existing_run: Mapping[str, Any],
    user_id: str,
    *,
    get_owner_fn: Callable[[str], Awaitable[str | None]],
    thread_id: str | None = None,
) -> bool:
    """Single rule deciding whether duplicate-request conflict discloses ``existing_run``.

    A key names a run on any thread, so access is asked of the thread the run
    is on: a member whose access was revoked learns nothing from an old key.
    """
    ex_thread = str(existing_run.get("conversation_thread_id") or thread_id or "")
    if not ex_thread:
        return False
    try:
        owner_id = await get_owner_fn(ex_thread)
    except Exception:
        return False
    if owner_id is None:
        return False
    existing_sender = existing_run.get("user_id")
    if is_holder(owner_id):
        return existing_sender == user_id
    if existing_sender != user_id and not (owner_id == user_id and existing_sender is None):
        return False
    if not dalton_settings.is_dalton_multiuser_auth_enabled():
        return owner_id == user_id
    try:
        await dalton_sharing.require_thread_access(ex_thread, user_id)
    except (HTTPException, dalton_sharing.ColleagueAccessRevokedError):
        return False
    return True


async def refuse_undisclosed_duplicate(
    existing_run: Mapping[str, Any],
    user_id: str,
    *,
    get_owner_fn: Callable[[str], Awaitable[str | None]],
    thread_id: str,
    release: Callable[[], Awaitable[Any]],
    retract: Callable[[], Awaitable[Any]] | None,
) -> None:
    """Keep a dispatch from adopting another member's run: undo its admission and 409."""
    if await should_disclose_duplicate_run(
        existing_run, user_id, get_owner_fn=get_owner_fn, thread_id=thread_id
    ):
        return
    await release()
    if retract is not None:
        await retract()
    raise HTTPException(
        status_code=409,
        detail={"code": "duplicate_request", "message": "This request was already accepted."},
    )


async def task_message_sender(access: Access, thread_id: str, user_id: str) -> Any:
    """Who a message to a running subagent is named as; None on a thread only its owner uses."""
    if not access.is_shared and not (
        access.checks_senders
        and await thread_has_other_senders(
            thread_id, workspace_owner_id=access.owner_id, sender_id=user_id
        )
    ):
        return None
    from src.server.services.shared_workspaces.turn import member_sender

    return await member_sender(user_id)


async def name_thread_detail_senders(
    item: Any,
    thread: Mapping[str, Any],
    access: Access | None,
    viewer: str,
    *,
    name_fn: Callable[[list[Any], str], Awaitable[None]],
) -> None:
    """Attach ``item.shared`` on ``GET /threads/{id}``, preserving solo parity on Dalton."""
    if access is None:
        return
    if access.is_shared:
        await name_fn([item], viewer)
        return
    if not access.checks_senders:
        return
    owner_id = str(thread.get("user_id") or "")
    ws_owner_id = str(thread.get("workspace_owner_id") or access.owner_id or owner_id)
    is_cross_viewer = owner_id != viewer or ws_owner_id != viewer
    others = await thread_has_other_senders(
        item.thread_id, workspace_owner_id=ws_owner_id
    )
    if not is_cross_viewer and not others:
        item.shared = None
        return
    await name_fn([item], viewer)
    if item.shared is not None:
        item.shared.others_sent = others


async def enforce_thread_workspace_access(
    thread_id: str,
    meta: Mapping[str, Any],
    caller: str,
    *,
    conn: Any = None,
) -> Access | None:
    """Unified Dalton workspace admission hook for ``thread_access`` (runs before ``if owner == caller:``).

    Delegates all cross-user, deleted-workspace, sharing-off, and private-thread
    checks to :func:`src.dalton.sharing.require_thread_access`. Returns ``None``
    when upstream logic should handle the request (single-user mode, holder
    workspaces, or owner viewing own thread in own non-deleted workspace).
    Raises ``NoAccess`` (404/403) when denied, and returns
    ``Access(ws_owner, multi_sender=...)`` for admitted cross-user reads so they
    do not fall through to upstream's ``is_holder(owner)`` refusal.
    """
    if not dalton_settings.is_dalton_multiuser_auth_enabled():
        return None
    owner = meta.get("user_id")
    ws_owner = meta.get("workspace_owner_id")
    if is_holder(owner) or (ws_owner and is_holder(ws_owner)):
        return None
    owner_str = str(owner or "").strip()
    ws_owner_str = str(ws_owner or owner_str).strip()
    caller_str = str(caller or "").strip()

    if meta.get("workspace_status") == "deleted":
        raise NoAccess(status_code=404, detail="Thread not found")

    # Owner viewing own thread in own non-deleted workspace: let upstream owner branch run.
    if owner_str == caller_str and ws_owner_str == caller_str:
        return None

    ws_id = meta.get("workspace_id")
    ws_ref: dict[str, Any] | str | None = None
    if ws_id:
        ws_ref = {"workspace_id": ws_id, "user_id": ws_owner_str}
        if "workspace_status" in meta:
            ws_ref["status"] = meta["workspace_status"]
        if "workspace_config" in meta:
            ws_ref["config"] = meta["workspace_config"]

    try:
        await dalton_sharing.require_thread_access(
            thread_id,
            caller_str,
            owner_id=owner_str or None,
            workspace_owner_id=ws_owner_str or None,
            workspace_id=ws_ref,
            meta=meta,
            conn=conn,
        )
    except HTTPException as exc:
        if exc.status_code not in (403, 404):
            raise
        raise NoAccess(
            status_code=exc.status_code,
            detail="Thread not found" if exc.status_code == 404 else exc.detail,
        ) from None

    return Access(
        ws_owner_str,
        multi_sender=await checks_thread_senders(meta, conn=conn),
    )


def visible_thread_workspace_sql(
    ws_alias: str = "w",
    user_param: str = "%s",
) -> tuple[str, int]:
    """Single SQL predicate: own non-deleted workspace OR currently shared non-deleted workspace.

    Returns ``(sql_fragment, param_count)``. Empty outside multiuser auth so
    single-user deployments do not require ``dalton_workspace_sharing``.
    """
    if not dalton_settings.is_dalton_multiuser_auth_enabled():
        return "", 0
    if not dalton_settings.is_dalton_sharing_auth_enabled():
        return (
            f" AND {ws_alias}.status != 'deleted' AND {ws_alias}.user_id = {user_param}",
            1,
        )
    return (
        f" AND {ws_alias}.status != 'deleted' AND ("
        f"{ws_alias}.user_id = {user_param} OR {dalton_sharing.effective_shared_sql(f'{ws_alias}.workspace_id')}"
        f")",
        1,
    )


async def authorize_thread_read(
    thread_id: str,
    user_id: str,
    *,
    thread_access_fn: Callable[..., Awaitable[Access]],
) -> None:
    """Authorize read access for thread sub-routes (commands, tasks, provenance, feedback)."""
    if dalton_settings.is_dalton_multiuser_auth_enabled():
        meta = await conv_db.get_thread_auth_meta(thread_id)
        if meta is not None and is_holder(meta["user_id"]):
            await thread_access_fn(thread_id, user_id, meta=meta)
        else:
            await dalton_sharing.require_thread_access(thread_id, user_id)
    else:
        await thread_access_fn(thread_id, user_id)


async def authorize_replay_rows(
    rows: Any,
    thread_id: str,
    user_id: str,
    *,
    thread_access_fn: Callable[..., Awaitable[Access]],
) -> bool:
    """Authorize a replay read off rows already loaded, for the replay and its task frames.

    Returns whether the reader is a colleague rather than the owner: such a
    read projects in memory and writes nothing back.
    """
    if is_holder(rows.owner_id):
        if rows.owner_id != user_id:
            # A member of a shared workspace reads every thread in it.
            await thread_access_fn(thread_id, user_id)
        return False
    if dalton_settings.is_dalton_multiuser_auth_enabled():
        await dalton_sharing.require_thread_access(
            thread_id,
            user_id,
            owner_id=rows.owner_id,
            workspace_owner_id=rows.workspace_owner_id,
            workspace_id=rows.thread.get("workspace_id"),
        )
        return rows.owner_id != user_id
    if rows.owner_id != user_id:
        raise HTTPException(status_code=403, detail="Forbidden")
    return False


async def authorize_thread_seen(
    thread_id: str,
    user_id: str,
    *,
    meta: dict[str, Any] | None,
    thread_access_fn: Callable[..., Awaitable[Access]],
) -> tuple[dict[str, Any] | None, Access | None, dict[str, int] | None]:
    """Authorize ``mark_thread_seen`` and indicate whether to skip advancing the cursor."""
    if dalton_settings.is_dalton_multiuser_auth_enabled():
        if meta is not None and is_holder(meta["user_id"]):
            access = await thread_access_fn(thread_id, user_id, meta=meta)
            return meta, access, None
        thread_owner = await dalton_sharing.require_thread_access(thread_id, user_id)
        if str(thread_owner or "") != str(user_id):
            return meta, None, {"last_seen_run_seq": 0, "latest_run_seq": 0}
        return meta, None, None
    access = await thread_access_fn(thread_id, user_id, meta=meta)
    return meta, access, None


async def authorize_thread_write_or_share(
    thread_id: str,
    user_id: str,
    *,
    meta: dict[str, Any] | None = None,
    thread_access_fn: Callable[..., Awaitable[Access]],
) -> Access:
    """Authorize thread rename/archive/delete (PATCH/DELETE).

    Runs ``thread_access_fn`` first so private side-chats, personal-integration
    threads, deleted/unshared workspaces, and external callers all return 404
    before allowing the thread creator or workspace owner to manage the row.
    """
    if not dalton_settings.is_dalton_multiuser_auth_enabled():
        return await thread_access_fn(thread_id, user_id, meta=meta)
    if meta is None:
        meta = await conv_db.get_thread_auth_meta(thread_id)
        if meta is None:
            raise HTTPException(status_code=404, detail="Thread not found")
    if membership.teams_door_open() and is_holder(meta["user_id"]):
        return await thread_access_fn(thread_id, user_id, meta=meta)
    thread_owner = str(meta.get("thread_user_id") or meta.get("user_id") or "")
    ws_owner = str(meta.get("workspace_owner_id") or "").strip()
    # Run unified admission FIRST so private side-chats (is_shareable_thread=False),
    # personal-integration threads, deleted/unshared workspaces, and external callers
    # all answer 404 before any owner management check.
    try:
        access = await thread_access_fn(thread_id, user_id, meta=meta)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=404, detail="Thread not found") from exc
        raise
    if thread_owner == str(user_id):
        return access
    if ws_owner and ws_owner == str(user_id):
        return access
    await auth_api.require_thread_owner(thread_id, user_id)
    return access


def enforce_thread_model_owner_only(
    meta: Mapping[str, Any] | None, user_id: str
) -> None:
    """Restrict persisted thread model/tuning PATCH to the workspace owner on Dalton workspaces."""
    if not meta or not dalton_settings.is_dalton_multiuser_auth_enabled():
        return
    owner = meta.get("user_id")
    ws_owner = str(meta.get("workspace_owner_id") or owner or "").strip()
    if not ws_owner or is_holder(owner) or is_holder(ws_owner):
        return
    if ws_owner != str(user_id):
        raise HTTPException(
            status_code=403,
            detail={
                "type": "colleague_thread_setting",
                "message": "Only the workspace owner can change a thread's saved model and settings.",
            },
        )


async def project_thread_status_for_viewer(
    status: dict[str, Any],
    *,
    thread_id: str,
    meta: Mapping[str, Any],
    viewer: str,
    is_non_owner_reader: bool,
) -> dict[str, Any]:
    """Attach multi-sender turn fields to ``GET /status`` and hide owner-only slices.

    Single-sender threads owned by ``viewer`` keep their existing response keys
    unchanged. Cross-user/multi-sender threads expose ``can_send`` and
    ``active_turn_sender`` and mask another member's ``interrupted`` turn as
    ``running`` via upstream ``as_seen_by``.
    """
    from src.server.database.conversation.senders import latest_turn_sender
    from src.server.database.user import names_of
    from src.server.services.shared_workspaces.viewer import as_seen_by

    multi = await checks_thread_senders(meta)
    if not multi and not is_non_owner_reader:
        return status

    if is_non_owner_reader:
        status["token_totals"] = None
        status["pending_report_back"] = False
        status["report_back_run_id"] = None
        status["recent_report_back_run_ids"] = []
        status["owed_threads"] = []
        status["owed_report_kinds"] = []

    raw_status = status.get("status")
    active_sender_id: str | None = None
    if raw_status in ("running", "stopping", "interrupted"):
        active_sender_id = await latest_turn_sender(thread_id)
        if active_sender_id is not None:
            masked_status, masked_reason = as_seen_by(
                raw_status, status.get("interrupt_reason"), active_sender_id, viewer
            )
            status["status"] = masked_status
            if "interrupt_reason" in status or masked_status != raw_status:
                status["interrupt_reason"] = masked_reason

    ws_owner = str(meta.get("workspace_owner_id") or meta.get("user_id") or "").strip() or None
    others_sent = False
    if not is_non_owner_reader and active_sender_id in (None, viewer):
        others_sent = await thread_has_other_senders(
            thread_id, workspace_owner_id=ws_owner
        )

    if is_non_owner_reader or others_sent or (active_sender_id and active_sender_id != viewer):
        active_turn_sender = None
        if active_sender_id is not None:
            names = await names_of([active_sender_id])
            active_turn_sender = {
                "user_id": active_sender_id,
                "name": names.get(active_sender_id),
            }
        status["active_turn_sender"] = active_turn_sender
        status["can_send"] = not (
            raw_status in ("running", "stopping", "interrupted")
            and active_sender_id is not None
            and active_sender_id != viewer
            # The owner's next message ends another member's pause (``may_end_pause``).
            and not (raw_status == "interrupted" and viewer == ws_owner)
        )
    return status


async def authorize_workspace_read_for_listing(
    workspace: dict[str, Any] | None,
    user_id: str,
    *,
    workspace_access_fn: Callable[..., Awaitable[Access]],
) -> dict[str, Any] | None:
    """Authorize listing threads inside a non-holder workspace under the single ``shared`` rule."""
    if not dalton_settings.is_dalton_sharing_auth_enabled():
        await workspace_access_fn(workspace, user_id)
        return workspace

    await dalton_sharing.require_workspace_access(workspace, user_id)
    return workspace


async def cos_visible_workspace_filter(
    user_id: str,
    *,
    channel: str = "cos",
) -> tuple[str, list[Any]]:
    """Build SQL filter restricting CoS queries to own + CoS-visible colleague workspaces.

    Only applies when ``channel == "cos"``. Under multiuser auth:
    - When colleague sharing is off, returns ``(" AND w.user_id = %s", [user_id])``
      without querying ``list_colleague_cos_workspaces`` so pre-existing cross-user
      threads stay hidden from CoS even after sharing is disabled.
    - When colleague sharing is on, queries visible colleague workspaces.
    """
    if channel != "cos" or not dalton_settings.is_dalton_multiuser_auth_enabled():
        return "", []
    if not dalton_settings.is_dalton_sharing_auth_enabled():
        return " AND w.user_id = %s", [user_id]
    cos_items = await dalton_sharing.list_colleague_cos_workspaces(user_id)
    cos_ws_ids = [
        str(item["workspace_id"])
        for item in cos_items
        if item.get("workspace_id")
    ]
    return " AND (w.user_id = %s OR w.workspace_id = ANY(%s::uuid[]))", [
        user_id,
        cos_ws_ids,
    ]


async def authorize_foreign_thread_write(
    thread_id: str,
    user_id: str,
    thread_meta: dict[str, Any],
) -> Access:
    """Authorize writing/retrying an existing thread whose recorded owner differs from caller."""
    if not dalton_settings.is_dalton_multiuser_auth_enabled():
        raise HTTPException(status_code=403, detail="Forbidden")
    owner_id = str(thread_meta["user_id"])
    workspace_owner_id = thread_meta.get("workspace_owner_id")
    workspace_id = thread_meta.get("workspace_id")
    if dalton_sharing._sharing_auth_enabled():
        await dalton_sharing.require_thread_access(
            thread_id,
            user_id,
            owner_id=owner_id,
            workspace_owner_id=workspace_owner_id,
            workspace_id=workspace_id,
            meta=thread_meta,
        )
        eff_owner = str(workspace_owner_id or owner_id)
        return Access(
            eff_owner,
            multi_sender=await checks_thread_senders(thread_meta),
        )
    await dalton_sharing.require_thread_access(
        thread_id,
        user_id,
        owner_id=owner_id,
        workspace_owner_id=workspace_owner_id,
        workspace_id=workspace_id,
        meta=thread_meta,
    )
    raise HTTPException(status_code=403, detail="该功能尚未开放")


async def authorize_colleague_turn_workspace(
    workspace_or_id: dict[str, Any] | str,
    user_id: str,
    *,
    is_existing_colleague_thread: bool = False,
    conn: Any = None,
    workspace_access_fn: Callable[..., Awaitable[Access]] | None = None,
    fallback_workspace: dict[str, Any] | None = None,
) -> None:
    """Authorize colleague write admission for a turn or fork in a foreign workspace."""
    if not dalton_sharing._sharing_auth_enabled():
        if workspace_access_fn is None:
            from src.server.services.shared_workspaces.access import workspace_access

            workspace_access_fn = workspace_access
        target_ws = (
            fallback_workspace
            if fallback_workspace is not None
            else (workspace_or_id if isinstance(workspace_or_id, dict) else None)
        )
        await refuse_external_foreign_workspace(target_ws, user_id, conn=conn)
        await workspace_access_fn(target_ws, user_id)
        return

    req_kwargs: dict[str, Any] = {}
    if isinstance(workspace_or_id, dict):
        req_kwargs["workspace"] = workspace_or_id
        if conn is not None:
            req_kwargs["conn"] = conn
    else:
        req_kwargs["conn"] = conn

    try:
        await dalton_sharing.require_workspace_access(
            workspace_or_id, user_id, **req_kwargs
        )
    except HTTPException as exc:
        if is_existing_colleague_thread and exc.status_code in (403, 404):
            raise dalton_sharing.ColleagueAccessRevokedError() from exc
        raise


async def verify_locked_colleague_access(
    *,
    conn: Any,
    workspace: dict[str, Any],
    thread_id: str,
    turn_user_id: str | None,
    wakeup_notice_ids: Any,
) -> None:
    """Re-verify colleague access atomically under ``lock_run_workspace`` row lock."""
    if not dalton_settings.is_dalton_multiuser_auth_enabled():
        return
    ws_owner_id = str(workspace.get("user_id") or "")
    effective_user_id = str(
        turn_user_id or workspace.get("thread_user_id") or ws_owner_id
    )
    if not (effective_user_id and ws_owner_id and effective_user_id != ws_owner_id):
        return

    notices = isinstance(wakeup_notice_ids, (list, tuple)) and bool(wakeup_notice_ids)
    if notices:
        await dalton_sharing.verify_locked_wakeup_notices(
            conn,
            thread_id=thread_id,
            turn_user_id=effective_user_id,
            workspace=dict(workspace),
            wakeup_notice_ids=wakeup_notice_ids,
        )
        return

    try:
        await dalton_sharing.require_workspace_access(
            dict(workspace),
            effective_user_id,
            workspace=dict(workspace),
            conn=conn,
        )
    except HTTPException as exc:
        if exc.status_code in (403, 404):
            raise dalton_sharing.ColleagueAccessRevokedError() from exc
        raise


async def refuse_external_foreign_workspace(
    workspace: dict[str, Any] | None,
    user_id: str,
    *,
    conn: Any = None,
) -> None:
    """Ensure external members always receive 404 (not 403) on foreign workspaces."""
    if not workspace or str(workspace.get("user_id") or "") == str(user_id):
        return
    if not dalton_settings.is_dalton_multiuser_auth_enabled():
        return
    tier = (
        await dalton_sharing.get_user_tier(user_id, conn=conn)
        if conn is not None
        else await dalton_sharing.get_user_tier(user_id)
    )
    if tier == "external":
        raise HTTPException(status_code=404, detail="Workspace not found")


async def authorize_workspace_detail(
    workspace: dict[str, Any] | None,
    workspace_id: str,
    user_id: str,
    *,
    db_get_workspace: Callable[..., Awaitable[dict[str, Any] | None]],
    workspace_access_fn: Callable[..., Awaitable[Access]],
) -> dict[str, Any]:
    """Authorize ``GET /workspaces/{workspace_id}`` and attach access metadata."""
    sharing_on = dalton_sharing._sharing_auth_enabled()
    if not sharing_on:
        await refuse_external_foreign_workspace(workspace, user_id)
        await workspace_access_fn(workspace, user_id)
        assert workspace is not None
        return {
            **workspace,
            "can_write": True,
        }

    workspace = await dalton_sharing.require_workspace_access(workspace, user_id)
    if str(workspace.get("user_id")) == str(user_id):
        return {
            **workspace,
            "can_write": True,
        }
    return {
        **workspace,
        "sandbox_id": None,
        "computer_id": None,
        "can_write": True,
    }


async def authorize_workspace_files_read(
    workspace: dict[str, Any] | None,
    user_id: str,
    *,
    workspace_access_fn: Callable[..., Awaitable[Access]],
) -> tuple[dict[str, Any], bool]:
    """Authorize read access for workspace file listing/resolution routes."""
    if not dalton_sharing._sharing_auth_enabled():
        await refuse_external_foreign_workspace(workspace, user_id)
        await workspace_access_fn(workspace, user_id)
        assert workspace is not None
        return workspace, False

    ws = await dalton_sharing.require_workspace_access(workspace, user_id)
    return ws, ws.get("user_id") != user_id


async def authorize_viewer_file_grant(
    workspace: dict[str, Any] | None,
    viewer_id: str,
    *,
    workspace_access_fn: Callable[..., Awaitable[Access]],
    member_or_404_fn: Callable[..., Awaitable[Access]] | None = None,
) -> None:
    """Recheck access on every read of a viewer-bound (``w1.``) file grant.

    Upstream shared workspaces stay on ``workspace_access_fn``. Dalton colleague
    grants re-run ``require_workspace_access`` so moving a workspace to a brought
    computer or turning sharing off invalidates the grant immediately.
    """
    if member_or_404_fn is None:
        from src.server.services.shared_workspaces.access import member_or_404

        member_or_404_fn = member_or_404

    if workspace is None or is_holder(workspace.get("user_id")):
        await member_or_404_fn(workspace_access_fn(workspace, viewer_id))
        return
    if dalton_sharing._sharing_auth_enabled():
        try:
            await dalton_sharing.require_workspace_access(
                workspace, viewer_id, workspace=workspace
            )
        except HTTPException:
            raise HTTPException(status_code=404, detail="Not found") from None
        return
    await member_or_404_fn(workspace_access_fn(workspace, viewer_id))


async def authorize_workspace_on_computer(
    workspace: dict[str, Any] | None,
    workspace_id: str,
    user_id: str,
    *,
    need: str,
    workspace_access_fn: Callable[..., Awaitable[Access]],
) -> tuple[dict[str, Any], Access]:
    """Authorize workspace access for ``reached_workspace_on_computer`` (read == write)."""
    if not dalton_sharing._sharing_auth_enabled():
        await refuse_external_foreign_workspace(workspace, user_id)
        access = await workspace_access_fn(workspace, user_id)
        assert workspace is not None
        return workspace, access

    ws = await dalton_sharing.require_workspace_access(
        workspace_id,
        user_id,
        workspace=workspace,
    )
    return ws, Access(str(ws["user_id"]))


async def authorize_colleague_workspace_write(
    workspace: Mapping[str, Any] | None,
    workspace_id: str,
    user_id: str,
    *,
    conn: Any = None,
    wrap_as_value_error: bool = False,
) -> None:
    """Verify caller has access to ``workspace`` (owner fast path; fail-closed otherwise)."""
    ws_owner = str((workspace or {}).get("user_id") or "").strip()
    caller = str(user_id or "").strip()
    if wrap_as_value_error:
        if ws_owner and caller and ws_owner == caller:
            return
    elif workspace is not None and workspace.get("user_id") == user_id:
        return

    if dalton_sharing._sharing_auth_enabled():
        if wrap_as_value_error and (not ws_owner or not caller):
            raise ValueError(
                "The automation's workspace does not belong to the automation owner"
            )
        if workspace is not None:
            eff_ws_id = str(workspace.get("workspace_id") or workspace_id or "").strip()
            try:
                await dalton_sharing.require_workspace_access(
                    eff_ws_id,
                    user_id,
                    workspace=dict(workspace),
                    **({"conn": conn} if conn is not None else {}),
                )
                return
            except dalton_sharing.ColleagueAccessRevokedError as exc:
                if wrap_as_value_error:
                    raise ValueError(
                        f"The automation's workspace does not belong to the automation owner: {exc}"
                    ) from exc
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except HTTPException as exc:
                if wrap_as_value_error and exc.status_code in (403, 404):
                    raise ValueError(
                        f"The automation's workspace does not belong to the automation owner: {exc.detail}"
                    ) from exc
                raise

    if wrap_as_value_error:
        if ws_owner and caller and ws_owner != caller:
            raise ValueError(
                "The automation's workspace does not belong to the automation owner"
            )
        return
    auth_api.require_workspace_owner(
        dict(workspace) if workspace is not None else None,
        user_id=user_id,
    )


async def reaches_thread(check: Awaitable[Access]) -> bool:
    """Whether ``thread_access`` lets the caller in, by an upstream shared
    workspace or by Dalton's own sharing. Upstream's ``verdict`` answers only
    for the first."""
    try:
        await check
    except (NoAccess, account.AccountSuspended, account.AccountUnknown):
        return False
    return True
