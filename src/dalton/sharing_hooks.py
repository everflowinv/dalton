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
from src.dalton.services import personal_integration_guard as pi_guard
from src.server.database import conversation as conv_db
from src.server.database.home_workspace import (
    is_home_id,
    is_home_stand_in_id,
    is_home_stand_in_row,
    is_reserved_row,
)
from src.server.database.shared_workspaces import is_holder
from src.server.services import membership
from src.server.services.shared_workspaces.access import Access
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


async def authorize_thread_read(
    thread_id: str,
    user_id: str,
    *,
    thread_access_fn: Callable[..., Awaitable[Access]],
) -> None:
    """Authorize read access for thread sub-routes (commands, tasks, provenance, feedback).

    Matches ``get_thread`` / ``replay_thread_messages`` / ``get_thread_status``:
    under multiuser auth (``supabase`` or ``local``), non-holder threads always go
    through ``require_thread_access(..., channel="web", need="read")`` so sharing-off
    isolation, external 404, and personal-integration 404 behave identically across modes.
    """
    if dalton_settings.is_dalton_multiuser_auth_enabled():
        meta = await conv_db.get_thread_auth_meta(thread_id)
        if meta is not None and is_holder(meta["user_id"]):
            await thread_access_fn(thread_id, user_id, meta=meta)
        else:
            await dalton_sharing.require_thread_access(
                thread_id, user_id, channel="web", need="read"
            )
    else:
        await thread_access_fn(thread_id, user_id)


async def authorize_thread_seen(
    thread_id: str,
    user_id: str,
    *,
    meta: dict[str, Any] | None,
    thread_access_fn: Callable[..., Awaitable[Access]],
) -> tuple[dict[str, Any] | None, Access | None, dict[str, int] | None]:
    """Authorize ``mark_thread_seen`` and indicate whether to skip advancing the cursor.

    Returns ``(meta, access, skip_response)`` where ``meta`` is always preserved for the
    owner path so upstream ``is_group_chat(meta)`` stays accurate, and ``skip_response``
    is ``{"last_seen_run_seq": 0, "latest_run_seq": 0}`` when a colleague views another
    user's thread (otherwise ``None``).
    """
    if dalton_settings.is_dalton_multiuser_auth_enabled():
        if meta is not None and is_holder(meta["user_id"]):
            access = await thread_access_fn(thread_id, user_id, meta=meta)
            return meta, access, None
        thread_owner = await dalton_sharing.require_thread_access(
            thread_id, user_id, channel="web", need="read"
        )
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

    Uses ``is_dalton_multiuser_auth_enabled()`` and keeps both
    ``enforce_personal_thread_owner_only`` and ``_guard_thread_not_foreign_home_stand_in``
    ahead of ``require_thread_owner`` so foreign personal-integration private threads
    and pre-existing threads in another user's Home stand-in stay 404 (never 403 or
    allowed) in both Supabase and local modes.
    """
    if not dalton_settings.is_dalton_multiuser_auth_enabled():
        return await thread_access_fn(thread_id, user_id, meta=meta)
    if membership.teams_door_open():
        if meta is None:
            meta = await conv_db.get_thread_auth_meta(thread_id)
        if meta is not None and is_holder(meta["user_id"]):
            return await thread_access_fn(thread_id, user_id, meta=meta)
    if meta is not None:
        thread_owner = str(meta.get("thread_user_id") or meta.get("user_id") or "")
        if thread_owner != str(user_id):
            await pi_guard.enforce_personal_thread_owner_only(
                thread_id,
                user_id,
                thread_owner=thread_owner or None,
                meta=meta,
            )
    else:
        await pi_guard.enforce_personal_thread_owner_only(thread_id, user_id)
    guard_ws = (
        {
            "workspace_id": meta.get("workspace_id"),
            "user_id": meta.get("workspace_owner_id"),
            "config": meta.get("workspace_config"),
        }
        if meta is not None and "workspace_config" in meta
        else None
    )
    try:
        await dalton_sharing._guard_thread_not_foreign_home_stand_in(
            thread_id, user_id, workspace_id=guard_ws, meta=meta
        )
    except HTTPException as exc:
        # A foreign Home's 403 defers to require_thread_owner, which answers an
        # external caller 404 (no existence probe) and everyone else 403.
        if exc.status_code != 403:
            raise
    await auth_api.require_thread_owner(thread_id, user_id)
    return Access(user_id)


async def authorize_workspace_read_for_listing(
    workspace: dict[str, Any] | None,
    workspace_id: str,
    user_id: str,
    *,
    db_get_workspace: Callable[..., Awaitable[dict[str, Any] | None]],
    workspace_access_fn: Callable[..., Awaitable[Access]],
) -> tuple[dict[str, Any] | None, str | None]:
    """Authorize listing threads inside a non-holder workspace.

    Returns ``(workspace, owner_filter)`` where ``owner_filter`` is set only when
    colleague sharing and dispatch are enabled and a caller lists their own historical
    threads inside a hidden colleague workspace.
    """
    if not dalton_settings.is_dalton_sharing_auth_enabled():
        await workspace_access_fn(workspace, user_id)
        return workspace, None

    try:
        await dalton_sharing.require_workspace_access(
            workspace, user_id, channel="web", need="read"
        )
        return workspace, None
    except HTTPException as exc:
        if exc.status_code == 404 and dalton_settings.is_colleague_dispatch_enabled():
            if workspace is None:
                workspace = await db_get_workspace(
                    workspace_id, include_deleted=True
                )
            if (
                workspace is not None
                and not is_reserved_row(workspace)
                and not is_holder(workspace.get("user_id"))
                and str(workspace.get("user_id") or "") != str(user_id)
                and await conv_db.user_has_threads_in_workspace(workspace_id, user_id)
            ):
                return workspace, user_id
        raise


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
    """Authorize writing/retrying an existing thread whose recorded owner differs from caller.

    Outer guard uses ``is_dalton_multiuser_auth_enabled()`` so external members and
    private threads always get 404 (never 403) even when colleague sharing is off.
    Calls ``require_thread_access`` exactly once (§9 item 3).
    """
    if not dalton_settings.is_dalton_multiuser_auth_enabled():
        raise HTTPException(status_code=403, detail="Forbidden")
    owner_id = str(thread_meta["user_id"])
    workspace_owner_id = thread_meta.get("workspace_owner_id")
    workspace_id = thread_meta.get("workspace_id")
    if (
        dalton_settings.is_dalton_sharing_auth_enabled()
        and dalton_settings.is_colleague_dispatch_enabled()
    ):
        await dalton_sharing.require_thread_access(
            thread_id,
            user_id,
            channel="web",
            need="write",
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
        channel="web",
        need="read",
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
    channel: str = "web",
    is_tail_turn: bool = False,
    is_existing_colleague_thread: bool = False,
    conn: Any = None,
    workspace_access_fn: Callable[..., Awaitable[Access]] | None = None,
    fallback_workspace: dict[str, Any] | None = None,
) -> None:
    """Authorize colleague write admission for a turn or fork in a foreign workspace."""
    if not dalton_settings.is_dalton_sharing_auth_enabled():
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

    req_kwargs: dict[str, Any] = {"channel": channel}
    if isinstance(workspace_or_id, dict):
        req_kwargs["workspace"] = workspace_or_id
        if conn is not None:
            req_kwargs["conn"] = conn
    else:
        req_kwargs["conn"] = conn

    if not dalton_settings.is_colleague_dispatch_enabled():
        await dalton_sharing.require_workspace_access(
            workspace_or_id, user_id, need="read", **req_kwargs
        )
        raise HTTPException(status_code=403, detail="该功能尚未开放")

    if not is_tail_turn:
        try:
            await dalton_sharing.require_workspace_access(
                workspace_or_id, user_id, need="write", **req_kwargs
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
    is_tail_turn: bool,
    run_metadata: dict[str, Any] | None,
    retry_of_run_id: str | None,
    request: Any,
    wakeup_notice_ids: Any,
    is_internal: bool,
    is_dispatch: bool,
    is_internal_dispatch: bool,
    query_type: Any,
    report_source: Any,
    report_source_kind: Any,
    report_source_id: Any,
    origin_channel: str | None,
) -> bool:
    """Re-verify colleague access atomically under ``lock_run_workspace`` row lock.

    Outer guard uses ``is_dalton_multiuser_auth_enabled()`` so closing colleague
    sharing still fails closed for pre-existing cross-user threads. Returns ``True``
    only when a ledger-verified tail turn proceeds with no new work.
    """
    if not dalton_settings.is_dalton_multiuser_auth_enabled():
        return False
    ws_owner_id = str(workspace.get("user_id") or "")
    effective_user_id = str(
        turn_user_id or workspace.get("thread_user_id") or ws_owner_id
    )
    if not (effective_user_id and ws_owner_id and effective_user_id != ws_owner_id):
        return False
    if is_tail_turn:
        if isinstance(run_metadata, dict):
            run_metadata["tail_turn_no_new_work"] = True
        return True

    t_meta = workspace.get("thread_metadata")
    eff_retry_id = retry_of_run_id or getattr(request, "retry_of_run_id", None)
    notices = isinstance(wakeup_notice_ids, (list, tuple)) and bool(wakeup_notice_ids)
    resumable_retry = bool(
        notices and eff_retry_id
    ) and await dalton_sharing.verify_server_tail_turn(
        conn=conn,
        thread_id=thread_id,
        request=request,
        is_internal=is_internal,
        is_dispatch=is_dispatch,
        is_internal_dispatch=is_internal_dispatch,
        query_type=query_type,
        report_source=report_source,
        report_source_kind=report_source_kind,
        report_source_id=report_source_id,
        retry_of_run_id=eff_retry_id,
    )
    if notices and not resumable_retry:
        await dalton_sharing.verify_locked_wakeup_notices(
            conn,
            thread_id=thread_id,
            turn_user_id=effective_user_id,
            workspace=dict(workspace),
            wakeup_notice_ids=wakeup_notice_ids,
            thread_meta=t_meta if isinstance(t_meta, dict) else None,
        )
        return False

    dispatched_channel = (
        (t_meta.get("dispatched_by") or {}).get("channel")
        if isinstance(t_meta, dict)
        and isinstance(t_meta.get("dispatched_by"), dict)
        else None
    )
    effective_channel = str(origin_channel or dispatched_channel or "web")
    revoked = False
    try:
        await dalton_sharing.require_workspace_access(
            dict(workspace),
            effective_user_id,
            channel=effective_channel,
            need="write",
            workspace=dict(workspace),
            conn=conn,
        )
    except HTTPException as exc:
        if exc.status_code in (403, 404):
            revoked = True
        else:
            raise
    except dalton_sharing.ColleagueAccessRevokedError:
        revoked = True
    if revoked:
        if await dalton_sharing.verify_server_tail_turn(
            conn=conn,
            thread_id=thread_id,
            request=request,
            is_internal=is_internal,
            is_dispatch=is_dispatch,
            is_internal_dispatch=is_internal_dispatch,
            query_type=query_type,
            report_source=report_source,
            report_source_kind=report_source_kind,
            report_source_id=report_source_id,
            retry_of_run_id=eff_retry_id,
        ):
            if isinstance(run_metadata, dict):
                run_metadata["tail_turn_no_new_work"] = True
            return True
        raise dalton_sharing.ColleagueAccessRevokedError()
    return False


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
    if not dalton_settings.is_dalton_sharing_auth_enabled():
        await refuse_external_foreign_workspace(workspace, user_id)
        await workspace_access_fn(workspace, user_id)
        assert workspace is not None
        return {
            **workspace,
            "effective_web_access": "owner",
            "colleague_dispatch_enabled": False,
        }

    try:
        workspace = await dalton_sharing.require_workspace_access(
            workspace, user_id, channel="web", need="read"
        )
        if str(workspace.get("user_id")) == str(user_id):
            return {
                **workspace,
                "effective_web_access": "owner",
                "colleague_dispatch_enabled": dalton_settings.is_colleague_dispatch_enabled(),
            }
        sh = await dalton_sharing.get_workspace_sharing(str(workspace["workspace_id"]))
        eff = str(sh.get("web_access") or "ro")
        if eff not in ("ro", "rw"):
            eff = "ro"
        return {
            **workspace,
            "sandbox_id": None,
            "computer_id": None,
            "effective_web_access": eff,
            "colleague_dispatch_enabled": dalton_settings.is_colleague_dispatch_enabled(),
        }
    except HTTPException as exc:
        if exc.status_code == 404 and dalton_settings.is_colleague_dispatch_enabled():
            if await dalton_sharing.get_user_tier(user_id) == "external":
                raise
            if workspace is None:
                workspace = await db_get_workspace(workspace_id, include_deleted=True)
            if (
                workspace is not None
                and not is_reserved_row(workspace)
                and not is_holder(workspace.get("user_id"))
                and str(workspace.get("user_id") or "") != str(user_id)
                and await conv_db.user_has_threads_in_workspace(workspace_id, user_id)
            ):
                return {
                    **workspace,
                    "description": None,
                    "config": None,
                    "sandbox_id": None,
                    "computer_id": None,
                    "dir_name": None,
                    "previous_dir_names": [],
                    "computer_root_dir": None,
                    "previous_root_dirs": [],
                    "effective_web_access": "thread_only",
                    "colleague_dispatch_enabled": True,
                }
        raise


async def authorize_workspace_files_read(
    workspace: dict[str, Any] | None,
    user_id: str,
    *,
    workspace_access_fn: Callable[..., Awaitable[Access]],
) -> tuple[dict[str, Any], bool]:
    """Authorize read access for workspace file listing/resolution routes."""
    if not dalton_settings.is_dalton_sharing_auth_enabled():
        await refuse_external_foreign_workspace(workspace, user_id)
        await workspace_access_fn(workspace, user_id)
        assert workspace is not None
        return workspace, False

    ws = await dalton_sharing.require_workspace_access(
        workspace, user_id, channel="web", need="read"
    )
    return ws, ws.get("user_id") != user_id


async def authorize_workspace_on_computer(
    workspace: dict[str, Any] | None,
    workspace_id: str,
    user_id: str,
    *,
    need: str,
    workspace_access_fn: Callable[..., Awaitable[Access]],
) -> tuple[dict[str, Any], Access]:
    """Authorize workspace read/write access for ``reached_workspace_on_computer``."""
    if not dalton_settings.is_dalton_sharing_auth_enabled():
        await refuse_external_foreign_workspace(workspace, user_id)
        access = await workspace_access_fn(workspace, user_id)
        assert workspace is not None
        return workspace, access

    ws = await dalton_sharing.require_workspace_access(
        workspace_id,
        user_id,
        channel="web",
        need="write" if need == "write" else "read",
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
    """Verify caller has web write access to ``workspace`` (owner fast path; fail-closed otherwise).

    Replaces the redundant ``is_coverage_units_enabled() and is_dalton_supabase_auth_enabled()``
    pair with ``is_dalton_sharing_auth_enabled()`` for automation delivery, target validation,
    and executor re-checks.
    """
    ws_owner = str((workspace or {}).get("user_id") or "").strip()
    caller = str(user_id or "").strip()
    if wrap_as_value_error:
        if ws_owner and caller and ws_owner == caller:
            return
    elif workspace is not None and workspace.get("user_id") == user_id:
        return

    if dalton_settings.is_dalton_sharing_auth_enabled():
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
                    channel="web",
                    need="write",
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
