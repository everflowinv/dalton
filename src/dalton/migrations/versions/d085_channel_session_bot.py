"""Dalton d085: add nullable ``override_bot_id`` column to channel session generations.

Allows a 1:1 DM channel session to point directly at a personal ``reach='all'``
Home Bot's continuous conversation, mutually exclusive with
``override_workspace_id``. Deleting the bot clears ``override_bot_id`` via FK
``ON DELETE SET NULL``.

Revision ID: d085
Revises: d084
Create Date: 2026-12-15
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d085"
down_revision: str | None = "d084"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE dalton_channel_session_generations
            ADD COLUMN IF NOT EXISTS override_bot_id UUID NULL
            REFERENCES bots(bot_id) ON DELETE SET NULL
        """
    )
    op.execute(
        """
        ALTER TABLE dalton_channel_session_generations
            DROP CONSTRAINT IF EXISTS ck_dalton_channel_session_target_exclusive,
            ADD CONSTRAINT ck_dalton_channel_session_target_exclusive
            CHECK (NOT (override_workspace_id IS NOT NULL AND override_bot_id IS NOT NULL))
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dalton_channel_session_gen_bot
            ON dalton_channel_session_generations (override_bot_id)
            WHERE override_bot_id IS NOT NULL
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP INDEX IF EXISTS idx_dalton_channel_session_gen_bot")
    op.execute(
        """
        ALTER TABLE dalton_channel_session_generations
            DROP CONSTRAINT IF EXISTS ck_dalton_channel_session_target_exclusive,
            DROP COLUMN IF EXISTS override_bot_id
        """
    )
