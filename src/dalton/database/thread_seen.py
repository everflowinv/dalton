"""A user's unread threads: marking them all read, and telling a scheduled task's apart."""

from __future__ import annotations

import logging
from typing import Any

from psycopg.rows import tuple_row

from src.server.contracts.turn_kinds import run_origin
from src.server.database.conversation.threads_read import (
    owned_threads,
    snapshot_sql,
)
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

# The feed snapshot's own ``unseen`` branch, with no cap (a NULL limit).
_MARK_ALL_SEEN_SQL = f"""
    UPDATE conversation_threads ct
       SET last_seen_run_seq = GREATEST(ct.last_seen_run_seq, s.latest_run_seq)
      FROM ({snapshot_sql(owned_threads("%s"), "%s")}) s
     WHERE s.branch = 'unseen'
       AND ct.conversation_thread_id = s.conversation_thread_id
"""


async def mark_all_threads_seen(user_id: str) -> int:
    """Move the user's read cursor to the newest finished run on every thread
    they own. Returns how many threads were unread."""
    async with get_db_connection() as conn, conn.cursor() as cur:
        await cur.execute(_MARK_ALL_SEEN_SQL, (user_id, None))
        return cur.rowcount


async def add_run_origin(entries: list[dict[str, Any]]) -> None:
    """Give the feed snapshot's entries the ``origin`` a ``run_started`` event
    carries, so the app badge can leave a scheduled task's results out. A
    failed read leaves it off: the snapshot is still worth sending."""
    if not entries:
        return
    try:
        async with get_db_connection() as conn, conn.cursor(row_factory=tuple_row) as cur:
            await cur.execute(
                "SELECT conversation_response_id::text, metadata FROM conversation_responses"
                " WHERE conversation_response_id = ANY(%s::uuid[])",
                ([entry["run_id"] for entry in entries],),
            )
            origins = {run_id: run_origin(meta or {}, None) for run_id, meta in await cur.fetchall()}
    except Exception as exc:
        logger.warning("thread-feed run origins read failed: %s", exc)
        return
    for entry in entries:
        if entry["run_id"] in origins:
            entry["origin"] = origins[entry["run_id"]]
