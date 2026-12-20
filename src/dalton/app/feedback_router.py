"""Admin read-only view of conversation feedback (``GET /api/v1/dalton/feedback``)."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query

from src.dalton.auth_guards import require_admin_member
from src.dalton.database.feedback import (
    DEFAULT_FEEDBACK_LIMIT,
    MAX_FEEDBACK_LIMIT,
    list_conversation_feedback,
)
from src.dalton.sharing import require_thread_reader
from src.server.utils.api import CurrentUserId

router = APIRouter(prefix="/api/v1/dalton/feedback", tags=["Dalton Feedback"])


async def _redact_unreadable_threads(
    items: list[dict[str, Any]],
    admin_user_id: str,
) -> list[dict[str, Any]]:
    """Keep each feedback row, but show a conversation title only when the
    admin could open that conversation (same check as the thread detail page)."""
    readable_by_thread: dict[str, bool] = {}
    out: list[dict[str, Any]] = []
    for item in items:
        row = dict(item)
        workspace_id = str(row.pop("workspace_id", "") or "").strip() or None
        thread_id = str(row.get("thread_id") or "").strip()
        if not thread_id:
            readable = False
        elif thread_id in readable_by_thread:
            readable = readable_by_thread[thread_id]
        else:
            try:
                await require_thread_reader(
                    thread_id,
                    admin_user_id,
                    workspace_id=workspace_id,
                )
            except HTTPException:
                readable = False
            else:
                readable = True
            readable_by_thread[thread_id] = readable

        row["thread_readable"] = readable
        if not readable:
            row["thread_title"] = None
        out.append(row)
    return out


@router.get("")
async def list_feedback_endpoint(
    user_id: CurrentUserId,
    rating: Literal["thumbs_down", "thumbs_up"] | None = Query(default=None),
    limit: int = Query(default=DEFAULT_FEEDBACK_LIMIT, ge=1, le=MAX_FEEDBACK_LIMIT),
) -> dict[str, list[dict[str, Any]]]:
    await require_admin_member(user_id)
    items = await list_conversation_feedback(rating=rating, limit=limit)
    return {"items": await _redact_unreadable_threads(items, user_id)}
