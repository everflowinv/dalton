"""Guard ``automation_stopped`` outbox notices against channel-bound origin threads.

Reuses existing channel-binding checks:
- ``harness.agent.middleware.runtime_context.surface.is_chat_app`` (plus
  ``conversation_threads.external_id``, set only by channel integrations), and
- ``src.dalton.database.channel_gateway._find_current_conversation_source``
  (covering ``dalton_channel_inbound_events``, ``dalton_channel_background_runs``,
  and ``dalton_channel_thread_watches``).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from harness.agent.middleware.runtime_context.surface import is_chat_app
from src.dalton.database import channel_gateway as cg_db
from src.server.utils.pg_sanitize import normalize_uuid

logger = logging.getLogger(__name__)


async def should_enqueue_automation_stopped(
    cur: Any,
    automation: Mapping[str, Any],
) -> bool:
    """Return True iff the automation's origin thread is NOT bound to an external channel."""
    thread_id = normalize_uuid(automation.get("saved_from_thread_id"))
    if thread_id is None:
        return False

    automation_id = str(automation.get("automation_id") or "")
    await cur.execute(
        """
        SELECT platform, external_id
        FROM conversation_threads
        WHERE conversation_thread_id = %s
        """,
        (thread_id,),
    )
    thread_row = await cur.fetchone()
    if isinstance(thread_row, Mapping):
        platform = thread_row.get("platform")
        external_id = str(thread_row.get("external_id") or "").strip()
        if is_chat_app(platform) or external_id:
            logger.info(
                "[automation_stopped] Skipping stop notice for automation %s: "
                "origin thread %s is channel-bound (platform=%r, has_external_id=%s)",
                automation_id,
                thread_id,
                platform,
                bool(external_id),
            )
            return False

    source_row = await cg_db._find_current_conversation_source(
        cur,
        user_id=None,
        run_id=None,
        thread_id=thread_id,
    )
    if source_row is not None:
        logger.info(
            "[automation_stopped] Skipping stop notice for automation %s: "
            "origin thread %s is channel-bound (platform=%r, source=%s)",
            automation_id,
            thread_id,
            source_row.get("platform"),
            source_row.get("_source_table"),
        )
        return False

    return True
