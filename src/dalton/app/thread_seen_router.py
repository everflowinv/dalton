"""Mark all of the caller's threads read (``/api/v1/dalton/threads/seen-all``)."""

from __future__ import annotations

import logging

from fastapi import APIRouter
from pydantic import BaseModel

from src.dalton.database.thread_seen import mark_all_threads_seen
from src.server.utils.api import CurrentUserId, handle_api_exceptions

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/dalton/threads", tags=["Dalton"])


class MarkAllSeenResponse(BaseModel):
    marked: int


@router.post("/seen-all", response_model=MarkAllSeenResponse)
@handle_api_exceptions("mark all threads seen", logger)
async def mark_all_threads_seen_endpoint(user_id: CurrentUserId) -> MarkAllSeenResponse:
    return MarkAllSeenResponse(marked=await mark_all_threads_seen(user_id))
