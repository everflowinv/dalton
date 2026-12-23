"""Dalton d095: drop ``web_access`` and ``cos_access`` from ``dalton_workspace_sharing``.

The ``shared`` switch (d093) replaced both columns, and v1.7 neither reads nor
writes them. A downgrade adds them back from ``shared``: an open workspace as
``rw``, any other at the column defaults.

Revision ID: d095
Revises: d094
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d095"
down_revision: str | None = "d094"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE dalton_workspace_sharing
            DROP COLUMN IF EXISTS web_access,
            DROP COLUMN IF EXISTS cos_access
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE dalton_workspace_sharing
            ADD COLUMN IF NOT EXISTS cos_access TEXT NOT NULL DEFAULT 'ro'
                CHECK (cos_access IN ('rw', 'ro', 'hidden')),
            ADD COLUMN IF NOT EXISTS web_access TEXT NOT NULL DEFAULT 'hidden'
                CHECK (web_access IN ('rw', 'ro', 'hidden'))
        """
    )
    op.execute(
        "UPDATE dalton_workspace_sharing SET web_access = 'rw', cos_access = 'rw' WHERE shared"
    )
