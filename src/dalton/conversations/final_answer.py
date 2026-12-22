"""Whether a finished run is the last word on what the person asked."""

from __future__ import annotations

from typing import get_args

from psycopg.rows import tuple_row

from src.server.contracts.turn_kinds import run_origin, run_unwatched
from src.server.database import pool
from src.server.models.chat import AnalystReport, CommandReport, TaskReport
from src.server.services.report_back.handoff.status import read_report_back_slice

#: The reports that carry an answer on: work the thread itself sent out coming
#: back. Any other notice (an agent's message, a stopped automation) opens
#: something nobody asked for. A restart's resume names no source.
_CARRY_ON = [
    get_args(report.model_fields["kind"].annotation)[0]
    for report in (AnalystReport, TaskReport, CommandReport)
]


async def not_final_reason(thread_id: str) -> str | None:
    """Why the thread's latest run is not a person's final answer, or None
    when it is. While background work is still owed another run follows; a
    failed read counts as owed."""
    async with pool.get_db_connection() as conn, conn.cursor(row_factory=tuple_row) as cur:
        await cur.execute(
            """
            SELECT r.metadata
              FROM conversation_responses r
              LEFT JOIN conversation_queries q
                ON q.conversation_thread_id = r.conversation_thread_id AND q.turn_index = r.turn_index
             WHERE r.conversation_thread_id = %s
               AND (r.metadata->>'run_origin' IS DISTINCT FROM 'report'
                    OR q.metadata->'report_source'->>'kind' <> ALL(%s))
             ORDER BY r.run_seq DESC
             LIMIT 1
            """,
            (thread_id, _CARRY_ON),
        )
        row = await cur.fetchone()
    asked = (row[0] if row else None) or {}
    # Only a run stamped as watched is a person's; one with no stamp is nobody's.
    if run_origin(asked, None) != "turn" or run_unwatched({"metadata": asked}) is not False:
        return "nobody_asked"
    owed = await read_report_back_slice(thread_id)
    if owed["pending_report_back"] is not False or owed["active_tasks"] or owed["active_commands"]:
        return "more_to_come"
    return None
