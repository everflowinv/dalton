"""Dalton d093: add ``shared`` column to ``dalton_workspace_sharing``.

Adds a single boolean sharing switch column (``shared BOOLEAN NOT NULL DEFAULT FALSE``)
and backfills ``TRUE`` for existing rows where ``web_access = 'rw'`` and the workspace
is not a ``Home``, ``Home`` stand-in, or ``former_home`` row.

No code reads ``shared`` yet (reading switches in step 3 / batch B). Existing write
paths keep ``shared`` in sync with ``web_access = 'rw'`` so this revision is a safe
rollback target for batch B.

Revision ID: d093
Revises: d092
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from src.dalton.settings import get_home_workspace_aliases
from src.server.database.home_workspace import (
    excluding_stand_in,
    home_id_sql,
    stand_in_id_sql,
)

revision: str = "d093"
down_revision: str | None = "d092"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NOT_FORMER_HOME_SQL = (
    "NOT ("
    "COALESCE(w.config, '{}'::jsonb) ? 'former_home' "
    "AND w.config->'former_home' NOT IN ('false'::jsonb, 'null'::jsonb, '\"\"'::jsonb, '0'::jsonb)"
    ")"
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE dalton_workspace_sharing
            ADD COLUMN IF NOT EXISTS shared BOOLEAN NOT NULL DEFAULT FALSE
        """
    )

    aliases = get_home_workspace_aliases()
    alias_clauses: list[str] = []
    bind_params: dict[str, str] = {}
    for idx, (uid, ws_id) in enumerate(sorted(aliases.items())):
        if not uid or not ws_id:
            continue
        u_key = f"alias_uid_{idx}"
        w_key = f"alias_wid_{idx}"
        alias_clauses.append(
            f"NOT (w.user_id = :{u_key} AND w.workspace_id = CAST(:{w_key} AS uuid))"
        )
        bind_params[u_key] = str(uid)
        bind_params[w_key] = str(ws_id)

    extra_alias_sql = (
        ("\n              AND " + "\n              AND ".join(alias_clauses))
        if alias_clauses
        else ""
    )
    backfill_sql = f"""
        UPDATE dalton_workspace_sharing s
           SET shared = TRUE
          FROM workspaces w
         WHERE w.workspace_id = s.workspace_id
           AND s.web_access = 'rw'
           AND w.status IS DISTINCT FROM 'unbound'
           AND w.workspace_id <> {home_id_sql("w.user_id")}
           AND w.workspace_id <> {stand_in_id_sql("w.user_id")}
           AND {excluding_stand_in("w")}
           AND {_NOT_FORMER_HOME_SQL}{extra_alias_sql}
    """
    if bind_params:
        op.execute(sa.text(backfill_sql).bindparams(**bind_params))
    else:
        op.execute(backfill_sql)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE dalton_workspace_sharing
            DROP COLUMN IF EXISTS shared
        """
    )
