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
   ``sharing.require_thread_access(...)``. Only
   403/404 denials skip a row; transient failures (such as 503) propagate.
   At most 2 readable rows are returned in SQL order.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from src.server.models.search import SearchResponse
    from src.server.services.search.text import Kind


class _SearchFn(Protocol):
    async def __call__(
        self,
        user_id: str,
        q: str,
        *,
        kinds: Collection[Kind],
        limit: int,
        cursor: str | None = None,
        workspace_id: str | None = None,
        thread_id: str | None = None,
        tasks: bool = True,
        shared: Sequence[str] = (),
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> SearchResponse: ...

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


def personal_visibility_sql(
    thread: str = "t",
    workspace_owner: str = "w.user_id",
    caller_param: str = "%(user_id)s",
) -> str:
    """SQL predicate keeping personal-integration threads visible only to their owner."""
    return (
        f"(COALESCE({thread}.user_id, {workspace_owner}) = {caller_param}"
        f" OR NOT COALESCE({thread}.has_personal_integration_data, FALSE))"
    )


def not_private_fork_sql(thread: str = "t") -> str:
    """Whether ``thread`` carries no private side-chat context. Unlike
    upstream's ``shareable_thread``, says nothing about bot conversations."""
    fork = f"{thread}.metadata->'fork'"
    return (
        f"(({fork}->>'kind') IS DISTINCT FROM 'side_chat'"
        f" AND ({fork}->>'private_context') IS DISTINCT FROM 'true')"
    )


def event_person_sql(thread: str = "t", workspace: str = "w") -> str:
    """The person a private thread's events are for: its starter, or for a
    thread holding personal integration data its owner when none is recorded."""
    return (
        f"CASE WHEN COALESCE({thread}.has_personal_integration_data, FALSE)"
        f" THEN COALESCE({thread}.created_by, {thread}.user_id, {workspace}.user_id)"
        f" ELSE {thread}.created_by END"
    )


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
    max_results: int = 2,
) -> list[dict[str, Any]]:
    """Filter non-own, non-shared rows via ``sharing.require_thread_access`` and keep at most ``max_results``."""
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
                    conn=conn,
                )
            except HTTPException as exc:
                if exc.status_code in (403, 404):
                    continue
                raise
            kept.append(clean)
        if len(kept) >= max_results:
            break
    return kept


async def _query_colleague_handle_candidates(
    user_id: str,
    handle_start: str,
    *,
    fetch_limit: int,
    needed: int,
    workspace_id: str | None = None,
    shared: Sequence[str] = (),
    since: datetime | None = None,
    until: datetime | None = None,
    after: Sequence[Any] | None = None,
) -> list[dict[str, Any]]:
    from psycopg.rows import dict_row

    from src.server.database import pool
    from src.server.database.conversation import _sql
    from src.server.database.search import read as search_db
    from src.server.database.search.sql import between

    with colleague_handle_scope(shared=True):
        colleague_select, colleague_where, _ = visible_sql_parts(
            "t", "w", "%(user_id)s"
        )
    if not colleague_where:
        return []
    colleague_pred = colleague_where.strip().removeprefix("OR ").strip()
    batch_size = max(1, fetch_limit)
    extra_where = ""
    base_params: dict[str, Any] = {
        "user_id": user_id,
        "handle_start": handle_start,
        "handle_like": f"{handle_start}%",
        "fetch_limit": batch_size,
    }
    if shared:
        base_params["shared"] = list(shared)
        extra_where += " AND NOT (w.workspace_id = ANY(%(shared)s::uuid[]))"
    if workspace_id is not None:
        base_params["workspace_id"] = workspace_id
        extra_where += " AND w.workspace_id = %(workspace_id)s::uuid"
    dated = between(search_db._THREAD_RECENCY, since, until, base_params)

    kept: list[dict[str, Any]] = []
    batch_after = after
    async with pool.get_db_connection() as conn:
        while len(kept) < needed:
            params = dict(base_params)
            keyset = search_db._THREAD_PAGE.after(batch_after, params)
            # Keep EXISTS handle-match clause and keyset ordering consistent with
            # upstream src/server/database/search/read.py (archived threads kept out
            # of colleague handles, so live is TRUE).
            sql = f"""
                SELECT t.conversation_thread_id::text AS thread_id,
                       t.workspace_id::text AS workspace_id, w.name AS workspace_name,
                       COALESCE(NULLIF(t.title, ''), first_query.content, '') AS title,
                       {search_db._AUTOMATION_NAME} AS automation_name,
                       {search_db._THREAD_RECENCY} AS updated_at,
                       t.is_pinned, NULLIF(t.title, '') IS NOT NULL AS has_title,
                       h.handle,
                       t.bot_id::text AS bot_id, t.bot_role,
                       {search_db._THREAD_LIVE} AS live{colleague_select}
                FROM conversation_threads t
                JOIN workspaces w ON w.workspace_id = t.workspace_id
                LEFT JOIN LATERAL ({_sql.first_query(untitled_only=True)}) first_query ON TRUE
                {_sql.CURRENT_HANDLE_JOIN}
                WHERE ({colleague_pred})
                  AND (w.status <> 'deleted' OR t.user_id = %(user_id)s)
                  AND t.archived_at IS NULL
                  AND NOT {_sql.group_chat('t')}
                  AND {_sql.not_side_chat()}
                  AND {personal_visibility_sql('t', 'w.user_id', '%(user_id)s')}
                  {extra_where}
                  AND EXISTS (
                      SELECT 1 FROM thread_handles th
                      WHERE th.thread_id = t.conversation_thread_id
                        AND th.handle LIKE %(handle_like)s
                        AND (th.handle = %(handle_start)s
                             OR (th.is_current AND NOT th.placeholder)))
                  {dated}
                  {keyset}
                ORDER BY {search_db._THREAD_PAGE.order_by}
                LIMIT %(fetch_limit)s
            """
            async with conn.transaction():
                async with conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        f"SET LOCAL statement_timeout = '{search_db._SEARCH_TIMEOUT}'"
                    )
                    await cur.execute(sql, params)
                    raw_rows = list(await cur.fetchall())
            if not raw_rows:
                break
            kept.extend(
                await filter_visible_rows(
                    user_id,
                    raw_rows,
                    shared_workspace_ids=shared,
                    active=True,
                    conn=conn,
                    max_results=needed - len(kept),
                )
            )
            if len(kept) >= needed or len(raw_rows) < batch_size:
                break
            last_raw = raw_rows[-1]
            batch_after = (bool(last_raw["live"]), last_raw["updated_at"], last_raw["thread_id"])
    return kept[:needed]


async def merge_colleague_handle_hits(
    user_id: str,
    q: str,
    response: SearchResponse,
    *,
    kinds: Collection[Kind],
    limit: int,
    cursor: str | None = None,
    workspace_id: str | None = None,
    thread_id: str | None = None,
    shared: Sequence[str] = (),
    since: datetime | None = None,
    until: datetime | None = None,
) -> SearchResponse:
    """Merge visible colleague-workspace thread handle prefix hits into a search response."""
    if thread_id is not None or "threads" not in kinds or "threads" in response.failed:
        return response
    import psycopg

    from src.dalton import sharing
    from src.server.database.search import read as search_db
    from src.server.services.search import query as search_service
    from src.server.services.search.text import (
        Cursor,
        decode_cursor,
        encode_cursor,
        split_terms,
    )

    handle_start = search_service._handle_start(q)
    if not handle_start:
        return response
    if not sharing._sharing_auth_enabled():
        return response
    if await sharing.get_user_tier(user_id) == "external":
        return response

    after: Sequence[Any] | None = None
    if cursor is not None:
        after = decode_cursor(cursor).key

    fetch_limit = max(COLLEAGUE_CANDIDATE_LIMIT, (limit + 1) * 2)
    try:
        visible_rows = await _query_colleague_handle_candidates(
            user_id,
            handle_start,
            fetch_limit=fetch_limit,
            needed=limit + 1,
            workspace_id=workspace_id,
            shared=shared,
            since=since,
            until=until,
            after=after,
        )
    except psycopg.errors.QueryCanceled:
        return response

    if not visible_rows:
        return response

    terms = split_terms(q)
    if response.corrected:
        # The raw ``q`` does match something, so answer it alone: later pages then
        # search the same word instead of the correction.
        response = response.model_copy(
            update={
                "threads": [],
                "turns": [],
                "files": [],
                "next_cursor": type(response.next_cursor)(),
                "corrected": None,
                "failed": [],
            }
        )

    by_id: dict[str, Any] = {hit.thread_id: hit for hit in response.threads}
    added = False
    for row in visible_rows:
        tid = row["thread_id"]
        if tid in by_id:
            continue
        match = search_db.ThreadMatch(
            thread_id=tid,
            workspace_id=row["workspace_id"],
            workspace_name=row["workspace_name"],
            title=row["title"],
            automation_name=row.get("automation_name"),
            updated_at=row["updated_at"],
            is_pinned=bool(row.get("is_pinned")),
            has_title=bool(row.get("has_title")),
            handle=row.get("handle"),
            bot_id=row.get("bot_id"),
            bot_role=row.get("bot_role"),
            live=bool(row.get("live", True)),
        )
        by_id[tid] = search_service._thread(match, terms)
        added = True

    if not added:
        return response

    merged = sorted(
        by_id.values(),
        key=lambda hit: (not hit.archived, hit.updated_at, hit.thread_id),
        reverse=True,
    )
    page = merged[:limit]
    if len(merged) > limit:
        last = page[-1]
        next_threads_cursor = encode_cursor(
            Cursor("threads", (not last.archived, last.updated_at, last.thread_id))
        )
    else:
        next_threads_cursor = response.next_cursor.threads
    return response.model_copy(
        update={
            "threads": page,
            "next_cursor": response.next_cursor.model_copy(
                update={"threads": next_threads_cursor}
            ),
        }
    )


async def search_with_colleague_handles(
    search_fn: _SearchFn,
    user_id: str,
    q: str,
    *,
    kinds: Collection[Kind],
    limit: int,
    cursor: str | None = None,
    workspace_id: str | None = None,
    thread_id: str | None = None,
    tasks: bool = True,
    shared: Sequence[str] = (),
    since: datetime | None = None,
    until: datetime | None = None,
) -> SearchResponse:
    """Run upstream search and merge visible colleague-workspace handle matches."""
    response = await search_fn(
        user_id,
        q,
        kinds=kinds,
        limit=limit,
        cursor=cursor,
        workspace_id=workspace_id,
        thread_id=thread_id,
        tasks=tasks,
        shared=shared,
        since=since,
        until=until,
    )
    return await merge_colleague_handle_hits(
        user_id,
        q,
        response,
        kinds=kinds,
        limit=limit,
        cursor=cursor,
        workspace_id=workspace_id,
        thread_id=thread_id,
        shared=shared,
        since=since,
        until=until,
    )
