"""Dalton d096: shared file comments and comment messages.

Stores comments posted by internal members on regular shared files (``/a/<code>``)
separately from the owner's private ``artifact_comments``. Includes agent-run
columns used by Round 5 (``ask_agent``), ``resolved_at`` on comments, and
``request_key`` idempotency on messages.

Revision ID: d096
Revises: d095
Create Date: 2026-12-24
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d096"
down_revision: str | None = "d095"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_shared_file_comments (
            comment_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            artifact_id UUID NOT NULL
                REFERENCES share_links(artifact_id) ON DELETE CASCADE,
            number INTEGER NOT NULL,
            version_seq INTEGER NOT NULL,
            path TEXT NOT NULL,
            file_sha256 VARCHAR(64),
            title TEXT,
            anchor JSONB NOT NULL
                CONSTRAINT dalton_sfc_anchor_obj CHECK (jsonb_typeof(anchor) = 'object'),
            status VARCHAR(16) NOT NULL DEFAULT 'open'
                CONSTRAINT dalton_sfc_status_chk CHECK (status IN ('open', 'resolved')),
            created_by_user_id VARCHAR(255) NOT NULL,
            created_by_name VARCHAR(255),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            resolved_at TIMESTAMPTZ,
            CONSTRAINT uq_dalton_sfc_number UNIQUE (artifact_id, number)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dalton_sfc_artifact_status
            ON dalton_shared_file_comments (artifact_id, status)
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_shared_file_comment_messages (
            message_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            comment_id UUID NOT NULL
                REFERENCES dalton_shared_file_comments(comment_id) ON DELETE CASCADE,
            seq INTEGER NOT NULL,
            author VARCHAR(16) NOT NULL
                CONSTRAINT dalton_sfcm_author_chk CHECK (author IN ('user', 'agent')),
            body TEXT NOT NULL DEFAULT '',
            written_by_user_id VARCHAR(255),
            written_by_name VARCHAR(255),
            request_key UUID,
            asked_agent BOOLEAN NOT NULL DEFAULT FALSE,
            attempt_id UUID,
            model_name VARCHAR(255),
            reasoning_effort VARCHAR(32),
            run_status VARCHAR(24)
                CONSTRAINT dalton_sfcm_run_status_chk CHECK (
                    (author = 'user' AND run_status IS NULL)
                    OR (author = 'agent' AND run_status IN (
                        'in_progress', 'completed', 'cancelled', 'interrupted', 'error'
                    ))
                ),
            cancel_requested_at TIMESTAMPTZ,
            run_error JSONB,
            run_usage JSONB,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ,
            completed_at TIMESTAMPTZ,
            CONSTRAINT uq_dalton_sfcm_seq UNIQUE (comment_id, seq)
        )
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_dalton_sfcm_active_run
            ON dalton_shared_file_comment_messages (comment_id)
            WHERE run_status = 'in_progress'
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dalton_sfcm_running_user
            ON dalton_shared_file_comment_messages (written_by_user_id)
            WHERE run_status = 'in_progress'
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_dalton_sfcm_request_key
            ON dalton_shared_file_comment_messages (written_by_user_id, request_key)
            WHERE request_key IS NOT NULL
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE IF EXISTS dalton_shared_file_comment_messages")
    op.execute("DROP TABLE IF EXISTS dalton_shared_file_comments")
