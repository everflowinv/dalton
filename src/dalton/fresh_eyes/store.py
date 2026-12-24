"""Raw psycopg3 storage for ``dalton_fresh_eyes_runs``."""

from __future__ import annotations

import logging
from typing import Any, Literal

from psycopg.rows import dict_row

from src.dalton.services.purge_fence import assert_thread_not_purging_tx
from src.llms.claude_code import is_claude_code_model
from src.server.database import pool
from src.server.database.sql_fences import advisory_key
from src.server.services.answer_model import reply_model_fields
from src.server.utils.pg_sanitize import SafeJson, strip_pg_nul_str

logger = logging.getLogger(__name__)

FreshEyesStatus = Literal[
    "in_progress",
    "completed",
    "cancelled",
    "interrupted",
    "error",
]

_COLUMNS = (
    "fresh_eyes_id, parent_thread_id, parent_response_id, parent_turn_index, "
    "user_id, current_attempt_user_id, question, question_modified, attachment_refs, "
    "model_name, reasoning_effort, current_attempt_id, status, cancel_requested_at, "
    "reply_text, process_items, sources, error, usage, created_at, completed_at"
)

_PUBLIC_ATTACHMENT_KEYS = ("index", "name", "mime_type", "size", "kind")


FRESH_EYES_LOCK_NAMESPACE = "fresh_eyes"
SHARED_COMMENT_LOCK_NAMESPACE = "shared_comment"


def advisory_lock_key(
    fresh_eyes_id: str, *, namespace: str = FRESH_EYES_LOCK_NAMESPACE
) -> int:
    """Signed bigint key for the per-run session advisory lock."""
    return advisory_key(namespace, str(fresh_eyes_id))


def _advisory_lock_pair(
    fresh_eyes_id: str, *, namespace: str = FRESH_EYES_LOCK_NAMESPACE
) -> tuple[int, int]:
    """Unsigned ``(classid, objid)`` halves matching ``pg_locks`` for an advisory key."""
    unsigned = advisory_lock_key(fresh_eyes_id, namespace=namespace) & 0xFFFFFFFFFFFFFFFF
    return unsigned >> 32, unsigned & 0xFFFFFFFF


def _sanitize_public_attachment_refs(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, dict):
            out.append({k: item[k] for k in _PUBLIC_ATTACHMENT_KEYS if k in item})
    return out


def _serialize_row(
    row: dict[str, Any] | None, *, include_internal: bool = False
) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    for key in ("fresh_eyes_id", "parent_thread_id", "parent_response_id", "current_attempt_id"):
        if out.get(key) is not None:
            out[key] = str(out[key])
    for key in ("cancel_requested_at", "created_at", "completed_at"):
        val = out.get(key)
        if val is not None and hasattr(val, "isoformat"):
            out[key] = val.isoformat()
    if not include_internal and "attachment_refs" in out:
        out["attachment_refs"] = _sanitize_public_attachment_refs(out["attachment_refs"])
    return out


async def _fetch_one(
    sql: str,
    params: tuple[Any, ...],
    *,
    conn: Any = None,
    write: bool = False,
    include_internal: bool = False,
) -> dict[str, Any] | None:
    if conn is not None:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            row = await cur.fetchone()
    else:
        async with pool.get_db_connection() as db_conn:
            if write:
                async with db_conn.transaction():
                    async with db_conn.cursor(row_factory=dict_row) as cur:
                        await cur.execute(sql, params)
                        row = await cur.fetchone()
            else:
                async with db_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(sql, params)
                    row = await cur.fetchone()
    return _serialize_row(row, include_internal=include_internal)


async def get_parent_turn(
    parent_thread_id: str,
    parent_response_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Look up turn metadata (question, query_type, sender, attachments, turn model, workspace)."""
    row = await _fetch_one(
        """
        SELECT
            r.conversation_response_id,
            r.conversation_thread_id,
            r.turn_index,
            r.user_id AS sender_id,
            r.metadata AS response_metadata,
            q.content AS question,
            q.type AS query_type,
            q.metadata AS query_metadata,
            t.workspace_id,
            t.user_id AS thread_owner_id
        FROM conversation_responses r
        JOIN conversation_threads t
          ON t.conversation_thread_id = r.conversation_thread_id
        LEFT JOIN conversation_queries q
          ON q.conversation_thread_id = r.conversation_thread_id
         AND q.turn_index = r.turn_index
        WHERE r.conversation_thread_id = %s
          AND r.conversation_response_id = %s
        """,
        (parent_thread_id, parent_response_id),
        conn=conn,
    )
    if row is None:
        return None
    q_meta = row.get("query_metadata") if isinstance(row.get("query_metadata"), dict) else {}
    r_meta = row.get("response_metadata") if isinstance(row.get("response_metadata"), dict) else {}
    raw_atts = q_meta.get("attachments")
    attachments = list(raw_atts) if isinstance(raw_atts, list) else []
    reply_fields = reply_model_fields({"metadata": {**q_meta, **r_meta}})
    rm = reply_fields.get("reply_model")
    turn_model = str(rm.get("id") or "").strip() or None if isinstance(rm, dict) else None
    return {
        "conversation_response_id": str(row["conversation_response_id"]),
        "conversation_thread_id": str(row["conversation_thread_id"]),
        "turn_index": int(row["turn_index"]),
        "sender_id": str(row["sender_id"] or row["thread_owner_id"] or ""),
        "query_type": row.get("query_type"),
        "question": str(row["question"] or ""),
        "attachments": attachments,
        "turn_model": turn_model,
        "workspace_id": str(row["workspace_id"]) if row.get("workspace_id") is not None else "",
        "thread_owner_id": str(row["thread_owner_id"] or ""),
    }


async def create_run(
    *,
    fresh_eyes_id: str,
    parent_thread_id: str,
    parent_response_id: str,
    parent_turn_index: int,
    user_id: str,
    question: str,
    question_modified: bool,
    model_name: str,
    reasoning_effort: str | None,
    attempt_id: str,
    attachment_refs: list[dict[str, Any]] | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Insert a new ``dalton_fresh_eyes_runs`` row in ``in_progress`` state."""
    sql = f"""
        INSERT INTO dalton_fresh_eyes_runs (
            fresh_eyes_id, parent_thread_id, parent_response_id, parent_turn_index,
            user_id, current_attempt_user_id, question, question_modified, attachment_refs,
            model_name, reasoning_effort, current_attempt_id, status
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'in_progress')
        RETURNING {_COLUMNS}
    """
    params = (
        fresh_eyes_id,
        parent_thread_id,
        parent_response_id,
        int(parent_turn_index),
        user_id,
        user_id,
        strip_pg_nul_str(question) or "",
        bool(question_modified),
        SafeJson(list(attachment_refs or [])),
        model_name,
        reasoning_effort,
        attempt_id,
    )
    if conn is not None:
        await assert_thread_not_purging_tx(conn, parent_thread_id)
        row = await _fetch_one(sql, params, conn=conn)
    else:
        async with pool.get_db_connection() as db_conn:
            async with db_conn.transaction():
                await assert_thread_not_purging_tx(db_conn, parent_thread_id)
                async with db_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(sql, params)
                    raw = await cur.fetchone()
                row = _serialize_row(raw)
    assert row is not None
    return row


async def get_run(
    fresh_eyes_id: str,
    *,
    conn: Any = None,
    include_internal: bool = False,
) -> dict[str, Any] | None:
    """Fetch a single fresh-eyes row by primary key."""
    return await _fetch_one(
        f"SELECT {_COLUMNS} FROM dalton_fresh_eyes_runs WHERE fresh_eyes_id = %s",
        (fresh_eyes_id,),
        conn=conn,
        include_internal=include_internal,
    )


async def list_runs_for_thread(
    parent_thread_id: str, *, conn: Any = None
) -> list[dict[str, Any]]:
    """List every fresh-eyes row belonging to ``parent_thread_id`` in display order."""
    sql = f"""
        SELECT {_COLUMNS}
        FROM dalton_fresh_eyes_runs
        WHERE parent_thread_id = %s
        ORDER BY parent_turn_index ASC, created_at ASC, fresh_eyes_id ASC
    """
    if conn is not None:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (parent_thread_id,))
            rows = await cur.fetchall()
    else:
        async with pool.get_db_connection() as db_conn:
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(sql, (parent_thread_id,))
                rows = await cur.fetchall()
    return [item for r in rows if (item := _serialize_row(r)) is not None]


async def list_for_turn_range(
    parent_thread_id: str,
    min_turn: int,
    max_turn: int,
    *,
    conn: Any = None,
) -> list[tuple[str, str, str]]:
    """Return ``[(fresh_eyes_id, current_attempt_id, status), ...]`` in turn range."""
    sql = """
        SELECT fresh_eyes_id::text, current_attempt_id::text, status
        FROM dalton_fresh_eyes_runs
        WHERE parent_thread_id = %s::uuid
          AND parent_turn_index BETWEEN %s AND %s
    """
    params = (parent_thread_id, int(min_turn), int(max_turn))
    if conn is not None:
        async with conn.cursor() as cur:
            await cur.execute(sql, params)
            rows = await cur.fetchall()
    else:
        async with pool.get_db_connection() as db_conn:
            async with db_conn.cursor() as cur:
                await cur.execute(sql, params)
                rows = await cur.fetchall()
    return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]


async def count_live_claude_code_runs(user_id: str, *, conn: Any = None) -> int:
    """Count live Claude Code runs (fresh eyes + shared comments) holding locks for ``user_id``."""
    fe_sql = """
        SELECT fresh_eyes_id::text, model_name
        FROM dalton_fresh_eyes_runs
        WHERE current_attempt_user_id = %s AND status = 'in_progress'
    """
    comment_sql = """
        SELECT message_id::text, model_name
        FROM dalton_shared_file_comment_messages
        WHERE author = 'agent'
          AND written_by_user_id = %s
          AND run_status = 'in_progress'
    """
    locks_sql = """
        SELECT classid::bigint, objid::bigint FROM pg_locks
        WHERE locktype = 'advisory' AND granted AND objsubid = 1
          AND database = (
            SELECT oid FROM pg_database
            WHERE datname = current_database()
          )
    """

    async def _run_on(db_conn: Any) -> int:
        async with db_conn.cursor() as cur:
            await cur.execute(fe_sql, (user_id,))
            fe_rows = await cur.fetchall()
        cc_pairs = {
            _advisory_lock_pair(str(r[0]), namespace=FRESH_EYES_LOCK_NAMESPACE)
            for r in fe_rows
            if is_claude_code_model(r[1])
        }
        async with db_conn.cursor() as cur:
            await cur.execute(comment_sql, (user_id,))
            comment_rows = await cur.fetchall()
        cc_pairs.update(
            _advisory_lock_pair(str(r[0]), namespace=SHARED_COMMENT_LOCK_NAMESPACE)
            for r in comment_rows
            if is_claude_code_model(r[1])
        )
        if not cc_pairs:
            return 0
        async with db_conn.cursor() as cur:
            await cur.execute(locks_sql)
            held = {(int(r[0]), int(r[1])) for r in await cur.fetchall()}
        return sum(1 for pair in cc_pairs if pair in held)

    if conn is not None:
        return await _run_on(conn)
    async with pool.get_db_connection() as db_conn:
        return await _run_on(db_conn)


async def request_cancel(
    fresh_eyes_id: str,
    *,
    expected_attempt_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Stamp ``cancel_requested_at`` only while ``in_progress`` (optionally fenced by attempt)."""
    clauses = ["fresh_eyes_id = %s", "status = 'in_progress'"]
    params: list[Any] = [fresh_eyes_id]
    if expected_attempt_id is not None:
        clauses.append("current_attempt_id = %s")
        params.append(expected_attempt_id)
    return await _fetch_one(
        f"""
        UPDATE dalton_fresh_eyes_runs
        SET cancel_requested_at = COALESCE(cancel_requested_at, NOW())
        WHERE {' AND '.join(clauses)}
        RETURNING {_COLUMNS}
        """,
        tuple(params),
        conn=conn,
        write=True,
    )


async def is_cancel_requested(
    fresh_eyes_id: str,
    attempt_id: str,
    *,
    conn: Any = None,
) -> bool:
    """Check whether durable cancel intent is set on the current attempt."""
    row = await _fetch_one(
        """
        SELECT 1 AS hit
        FROM dalton_fresh_eyes_runs
        WHERE fresh_eyes_id = %s
          AND current_attempt_id = %s
          AND status = 'in_progress'
          AND cancel_requested_at IS NOT NULL
        """,
        (fresh_eyes_id, attempt_id),
        conn=conn,
    )
    return row is not None


async def finalize_attempt(
    fresh_eyes_id: str,
    attempt_id: str,
    *,
    status: Literal["completed", "cancelled", "interrupted", "error"],
    reply_text: str,
    process_items: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    error: dict[str, Any] | None = None,
    usage: dict[str, Any] | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Atomically finalize an ``in_progress`` attempt.

    Whenever ``cancel_requested_at`` is already set, Postgres writes
    ``'cancelled'`` with ``error = NULL`` regardless of the attempted outcome,
    and returns the adopted row.
    """
    return await _fetch_one(
        f"""
        UPDATE dalton_fresh_eyes_runs
        SET status = CASE
                WHEN cancel_requested_at IS NOT NULL THEN 'cancelled'
                ELSE %s
            END,
            reply_text = %s,
            process_items = %s,
            sources = %s,
            error = CASE
                WHEN cancel_requested_at IS NOT NULL THEN NULL
                ELSE %s::jsonb
            END,
            usage = %s,
            completed_at = NOW()
        WHERE fresh_eyes_id = %s
          AND current_attempt_id = %s
          AND status = 'in_progress'
        RETURNING {_COLUMNS}
        """,
        (
            status,
            strip_pg_nul_str(reply_text) or "",
            SafeJson(list(process_items)),
            SafeJson(list(sources)),
            SafeJson(error) if error is not None else None,
            SafeJson(usage) if usage is not None else None,
            fresh_eyes_id,
            attempt_id,
        ),
        conn=conn,
        write=True,
    )


async def mark_interrupted(
    fresh_eyes_id: str,
    attempt_id: str,
    *,
    reply_text: str,
    process_items: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    error: dict[str, Any] | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Crash-recovery transition from ``in_progress`` to ``interrupted``."""
    return await finalize_attempt(
        fresh_eyes_id,
        attempt_id,
        status="interrupted",
        reply_text=reply_text,
        process_items=process_items,
        sources=sources,
        error=error or {"type": "interrupted", "message": "运行已中断"},
        usage=None,
        conn=conn,
    )


async def start_retry_attempt(
    fresh_eyes_id: str,
    new_attempt_id: str,
    *,
    parent_thread_id: str,
    user_id: str,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Atomically reset a failed, interrupted or stopped row in place for a new attempt."""
    sql = f"""
        UPDATE dalton_fresh_eyes_runs
        SET current_attempt_id = %s,
            current_attempt_user_id = %s,
            status = 'in_progress',
            cancel_requested_at = NULL,
            reply_text = '',
            process_items = '[]'::jsonb,
            sources = '[]'::jsonb,
            error = NULL,
            usage = NULL,
            completed_at = NULL
        WHERE fresh_eyes_id = %s
          AND status IN ('error', 'interrupted', 'cancelled')
        RETURNING {_COLUMNS}
    """
    params = (new_attempt_id, user_id, fresh_eyes_id)
    if conn is not None:
        await assert_thread_not_purging_tx(conn, parent_thread_id)
        return await _fetch_one(sql, params, conn=conn)
    async with pool.get_db_connection() as db_conn:
        async with db_conn.transaction():
            await assert_thread_not_purging_tx(db_conn, parent_thread_id)
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(sql, params)
                raw = await cur.fetchone()
            return _serialize_row(raw)


async def try_acquire_session_lock(
    conn: Any, fresh_eyes_id: str, *, namespace: str = FRESH_EYES_LOCK_NAMESPACE
) -> bool:
    """Try acquiring the session advisory lock on ``conn`` without blocking."""
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT pg_try_advisory_lock(%s)",
            (advisory_lock_key(fresh_eyes_id, namespace=namespace),),
        )
        row = await cur.fetchone()
    return bool(row and row[0])


async def release_session_lock(
    conn: Any, fresh_eyes_id: str, *, namespace: str = FRESH_EYES_LOCK_NAMESPACE
) -> None:
    """Best-effort release of the session advisory lock on ``conn``."""
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT pg_advisory_unlock(%s)",
            (advisory_lock_key(fresh_eyes_id, namespace=namespace),),
        )


async def is_advisory_lock_held(
    fresh_eyes_id: str, *, namespace: str = FRESH_EYES_LOCK_NAMESPACE
) -> bool | None:
    """Read-only ``pg_locks`` probe matching ``writer_guard.held_task_namespaces``."""
    high32, low32 = _advisory_lock_pair(fresh_eyes_id, namespace=namespace)
    try:
        async with pool.get_db_connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT 1 FROM pg_locks
                    WHERE locktype = 'advisory' AND granted AND objsubid = 1
                      AND classid::bigint = %s AND objid::bigint = %s
                      AND database = (
                        SELECT oid FROM pg_database
                        WHERE datname = current_database()
                      )
                    LIMIT 1
                    """,
                    (high32, low32),
                )
                return (await cur.fetchone()) is not None
    except Exception:
        logger.warning(
            "[%s] pg_locks probe failed for %s", namespace, fresh_eyes_id, exc_info=True
        )
        return None
