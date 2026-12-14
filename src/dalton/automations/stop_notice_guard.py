"""Channel-binding guard for threads that must not receive in-app-only notices.

Reuses existing channel-binding checks:
- ``harness.agent.middleware.runtime_context.surface.is_chat_app`` (plus
  ``conversation_threads.external_id``, set only by channel integrations), and
- ``src.dalton.database.channel_gateway._find_current_conversation_source``
  (covering ``dalton_channel_inbound_events``, ``dalton_channel_background_runs``,
  and ``dalton_channel_thread_watches``).

Shared by ``should_enqueue_automation_stopped`` (``automation_stopped`` outbox)
and ``is_channel_bound`` (``message_agent`` send guard).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from psycopg.rows import dict_row

from harness.agent.middleware.runtime_context.surface import is_chat_app
from src.dalton.database import channel_gateway as cg_db
from src.server.database import pool
from src.server.utils.pg_sanitize import normalize_uuid

logger = logging.getLogger(__name__)


#: What ``message_agent`` tells the model when the target conversation is
#: connected to an outside chat app.
CHANNEL_BOUND_NOT_SENT = (
    "Not sent: that conversation is connected to an outside chat app, "
    "which message_agent does not send to."
)


async def thread_is_channel_bound(cur: Any, thread_id: str | None) -> bool:
    """Return True iff ``thread_id`` is bound to an external chat channel.

    Uses the caller's ``dict_row`` cursor ``cur`` so transactional callers
    (such as ``should_enqueue_automation_stopped``) stay on one connection.
    """
    norm_tid = normalize_uuid(thread_id)
    if norm_tid is None:
        return False

    await cur.execute(
        """
        SELECT platform, external_id
        FROM conversation_threads
        WHERE conversation_thread_id = %s
        """,
        (norm_tid,),
    )
    thread_row = await cur.fetchone()
    if isinstance(thread_row, Mapping):
        platform = thread_row.get("platform")
        external_id = str(thread_row.get("external_id") or "").strip()
        if is_chat_app(platform) or external_id:
            logger.info(
                "[channel_guard] Thread %s is channel-bound "
                "(platform=%r, has_external_id=%s)",
                norm_tid,
                platform,
                bool(external_id),
            )
            return True

    source_row = await cg_db._find_current_conversation_source(
        cur,
        user_id=None,
        run_id=None,
        thread_id=norm_tid,
    )
    if source_row is not None:
        logger.info(
            "[channel_guard] Thread %s is channel-bound (platform=%r, source=%s)",
            norm_tid,
            source_row.get("platform"),
            source_row.get("_source_table"),
        )
        return True

    return False


async def is_channel_bound(thread_id: str | None) -> bool:
    """Return True iff ``thread_id`` is bound to an external chat channel."""
    norm_tid = normalize_uuid(thread_id)
    if norm_tid is None:
        return False
    async with pool.get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            return await thread_is_channel_bound(cur, norm_tid)


async def should_enqueue_automation_stopped(
    cur: Any,
    automation: Mapping[str, Any],
) -> bool:
    """Return True iff the automation's origin thread is NOT bound to an external channel."""
    thread_id = normalize_uuid(automation.get("saved_from_thread_id"))
    if thread_id is None:
        return False
    if await thread_is_channel_bound(cur, thread_id):
        logger.info(
            "[automation_stopped] Skipping stop notice for automation %s: "
            "origin thread %s is channel-bound",
            str(automation.get("automation_id") or ""),
            thread_id,
        )
        return False
    return True
