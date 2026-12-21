"""Dalton d090: drop unused ``dalton_org_library_title_meta``.

Upstream stopped publishing conversation threads into the org library, so the
title-metadata table created in d059 is no longer read or written anywhere in
``src/``.

Downgrade recreates the table identically to d059.

Revision ID: d090
Revises: d089
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d090"
down_revision: str | None = "d089"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE IF EXISTS dalton_org_library_title_meta")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_org_library_title_meta (
            item_id      UUID PRIMARY KEY,
            custom_title BOOLEAN NOT NULL DEFAULT FALSE,
            updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
