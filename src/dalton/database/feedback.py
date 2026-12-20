"""Read-only database queries for conversation feedback (``conversation_feedback``)."""

from __future__ import annotations

from typing import Any, Literal, Mapping

from psycopg.rows import dict_row

from src.dalton.database.members import iso_or_none, resolve_member_display_name
from src.server.database.pool import get_db_connection

FeedbackRating = Literal["thumbs_up", "thumbs_down"]
DEFAULT_FEEDBACK_LIMIT = 100
MAX_FEEDBACK_LIMIT = 200


def _format_feedback_row(row: Mapping[str, Any]) -> dict[str, Any]:
    raw_categories = row.get("issue_categories")
    categories = (
        [str(c) for c in raw_categories if c is not None and str(c).strip()]
        if isinstance(raw_categories, list)
        else []
    )
    raw_title = row.get("thread_title")
    thread_title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else None
    return {
        "feedback_id": str(row.get("conversation_feedback_id") or ""),
        "created_at": iso_or_none(row.get("created_at")),
        "member_display_name": resolve_member_display_name(
            name=row.get("member_name"),
            email=row.get("member_email"),
            user_id=row.get("user_id"),
        ),
        "thread_id": str(row.get("conversation_thread_id") or ""),
        "workspace_id": str(row.get("workspace_id") or "").strip(),
        "thread_title": thread_title,
        "turn_index": row.get("turn_index"),
        "rating": str(row.get("rating") or ""),
        "issue_categories": categories,
        "comment": row.get("comment") if isinstance(row.get("comment"), str) else None,
        "consent_human_review": bool(row.get("consent_human_review")),
    }


async def list_conversation_feedback(
    *,
    rating: FeedbackRating | None = None,
    limit: int = DEFAULT_FEEDBACK_LIMIT,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Return recent feedback entries joined with response, thread, and user display info."""
    safe_limit = max(1, min(int(limit), MAX_FEEDBACK_LIMIT))
    clauses: list[str] = []
    params: list[Any] = []
    if rating in ("thumbs_up", "thumbs_down"):
        clauses.append("f.rating = %s")
        params.append(rating)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(safe_limit)

    sql = f"""
        SELECT
            f.conversation_feedback_id,
            f.created_at,
            f.user_id,
            u.name AS member_name,
            u.email AS member_email,
            r.conversation_thread_id,
            t.workspace_id,
            t.title AS thread_title,
            r.turn_index,
            f.rating,
            f.issue_categories,
            f.comment,
            f.consent_human_review
        FROM conversation_feedback f
        JOIN conversation_responses r
            ON r.conversation_response_id = f.conversation_response_id
        JOIN conversation_threads t
            ON t.conversation_thread_id = r.conversation_thread_id
        LEFT JOIN users u
            ON u.user_id = f.user_id
        {where_sql}
        ORDER BY f.created_at DESC
        LIMIT %s
    """
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, tuple(params))
            rows = await cur.fetchall()
            return [_format_feedback_row(row) for row in rows if isinstance(row, Mapping)]
