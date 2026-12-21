"""Dalton d091: add ``dalton_team_skills`` table for deployment-wide team skills.

Each install stores a fresh UUID ``team_skill_id`` so object-storage keys
(``team-skills/<team_skill_id>/<hex>.zip``) are never shared across rows and
can be deleted directly after row commit without reference-counting locks.

Revision ID: d091
Revises: d090
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d091"
down_revision: str | None = "d090"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_team_skills (
            team_skill_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            name          TEXT NOT NULL UNIQUE,
            description   TEXT NOT NULL DEFAULT '',
            license       TEXT,
            frontmatter   JSONB NOT NULL DEFAULT '{}'::jsonb,
            allowed_tools TEXT[] NOT NULL DEFAULT '{}',
            content_hash  TEXT NOT NULL,
            archive_key   TEXT,
            archive_blob  BYTEA,
            archive_bytes INTEGER NOT NULL,
            file_count    INTEGER NOT NULL,
            uploaded_by   TEXT,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dalton_team_skills_archive_key
            ON dalton_team_skills (archive_key)
            WHERE archive_key IS NOT NULL
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP INDEX IF EXISTS idx_dalton_team_skills_archive_key")
    op.execute("DROP TABLE IF EXISTS dalton_team_skills")
