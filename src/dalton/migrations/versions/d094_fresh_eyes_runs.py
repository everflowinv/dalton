"""Dalton d094: add ``dalton_fresh_eyes_runs`` table for independent answers.

Stores each independent answer ("fresh eyes") run outside ``conversation_threads``
and ``conversation_responses`` so main-agent history, search, memory, and turn
endpoints never observe it. Foreign keys cascade on parent thread/response
deletion.

Revision ID: d094
Revises: d093
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d094"
down_revision: str | None = "d093"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_fresh_eyes_runs (
            fresh_eyes_id       UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            parent_thread_id    UUID NOT NULL
                REFERENCES conversation_threads(conversation_thread_id)
                ON DELETE CASCADE,
            parent_response_id  UUID NOT NULL
                REFERENCES conversation_responses(conversation_response_id)
                ON DELETE CASCADE,
            parent_turn_index   INTEGER NOT NULL,
            user_id             VARCHAR(255) NOT NULL,
            question            TEXT NOT NULL,
            question_modified   BOOLEAN NOT NULL DEFAULT FALSE,
            attachment_refs     JSONB NOT NULL DEFAULT '[]'::jsonb,
            model_name          TEXT NOT NULL,
            reasoning_effort    TEXT,
            current_attempt_id  UUID NOT NULL,
            current_attempt_user_id VARCHAR(255) NOT NULL,
            status              VARCHAR(20) NOT NULL
                CHECK (status IN ('in_progress', 'completed', 'cancelled', 'interrupted', 'error')),
            cancel_requested_at TIMESTAMPTZ,
            reply_text          TEXT NOT NULL DEFAULT '',
            process_items       JSONB NOT NULL DEFAULT '[]'::jsonb,
            sources             JSONB NOT NULL DEFAULT '[]'::jsonb,
            error               JSONB,
            usage               JSONB,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            completed_at        TIMESTAMPTZ
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dalton_fresh_eyes_parent_thread
            ON dalton_fresh_eyes_runs (parent_thread_id, parent_turn_index, created_at)
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP INDEX IF EXISTS idx_dalton_fresh_eyes_parent_thread")
    op.execute("DROP TABLE IF EXISTS dalton_fresh_eyes_runs")
