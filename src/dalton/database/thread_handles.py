"""Dalton thread-handle visibility SQL and read-access filter for colleague personal workspaces.

In Dalton, a member may read threads inside a colleague's personal workspace
(not in upstream ``shared_workspaces``) — both threads they dispatched there
and threads the colleague started in a Dalton-shared workspace. To ensure
handle resolution matches ``GET /threads/{id}`` and preserves upstream's
two-row ambiguity rule:

1. ``visible_sql_parts`` enables the colleague branch only when
   ``colleague_handle_scope(shared=True)`` is active (default ``False``, so
   direct ``db.visible`` callers such as upstream migration tests keep
   upstream's exact SQL) and ``sharing._sharing_auth_enabled()`` is active
   (which checks ``CapabilityId.COLLEAGUE_SHARING`` + Dalton sharing auth).
   When inactive, it returns ``("", "", "LIMIT 2")``.
2. When active, the SQL predicate admits candidate threads in non-shared
   (personal) workspaces owned by someone other than ``caller``
   (``w.user_id <> caller`` + ``personal_workspace_sql``) with a bounded cap
   ``LIMIT 20`` (``COLLEAGUE_CANDIDATE_LIMIT``) bounding per-candidate checks;
   when the first 20 candidates are all unreadable the handle resolves to
   nothing, even if a later row would be readable.
3. ``filter_visible_rows`` verifies every row that is neither in the caller's
   own workspace nor in ``shared_workspace_ids`` via
   ``sharing.require_thread_access(..., channel="web", need="read")``. Only
   403/404 denials skip a row; transient failures (such as 503) propagate.
   At most 2 readable rows are returned in SQL order.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

#: Hard cap on SQL candidates fetched before per-row read-access filtering.
COLLEAGUE_CANDIDATE_LIMIT = 20

_colleague_handles_allowed: ContextVar[bool] = ContextVar(
    "_colleague_handles_allowed", default=False
)


@contextmanager
def colleague_handle_scope(*, shared: bool) -> Iterator[None]:
    """Scope whether ``db.visible`` may include Dalton colleague workspaces."""
    token = _colleague_handles_allowed.set(bool(shared))
    try:
        yield
    finally:
        _colleague_handles_allowed.reset(token)


def visible_sql_parts(
    thread: str,
    workspace: str,
    caller_param: str,
) -> tuple[str, str, str]:
    """Return ``(select_extra, where_extra, limit_sql)`` for ``db.visible``."""
    if not _colleague_handles_allowed.get():
        return "", "", "LIMIT 2"
    from src.dalton import sharing

    if not sharing._sharing_auth_enabled():
        return "", "", "LIMIT 2"
    from src.server.database.conversation.thread_reach import personal_workspace_sql

    return (
        f", {workspace}.user_id AS _ws_owner",
        f"\n                       OR ({workspace}.user_id <> {caller_param}"
        f" AND {personal_workspace_sql(f'{thread}.workspace_id')})",
        f"LIMIT {COLLEAGUE_CANDIDATE_LIMIT}",
    )


async def filter_visible_rows(
    caller: str,
    rows: list[dict[str, Any]],
    *,
    shared_workspace_ids: Sequence[str],
    active: bool,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Filter non-own, non-shared rows via ``sharing.require_thread_access`` and keep at most 2."""
    if not active or not rows:
        return rows
    from fastapi import HTTPException

    from src.dalton import sharing

    shared_set = set(shared_workspace_ids)
    kept: list[dict[str, Any]] = []
    for row in rows:
        ws_owner = row.get("_ws_owner")
        clean = {k: v for k, v in row.items() if k != "_ws_owner"}
        if ws_owner == caller or clean.get("workspace_id") in shared_set:
            kept.append(clean)
        else:
            try:
                await sharing.require_thread_access(
                    clean["thread_id"],
                    caller,
                    channel="web",
                    need="read",
                    conn=conn,
                )
            except HTTPException as exc:
                if exc.status_code in (403, 404):
                    continue
                raise
            kept.append(clean)
        if len(kept) >= 2:
            break
    return kept
