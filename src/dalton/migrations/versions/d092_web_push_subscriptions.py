"""Dalton d092: add ``dalton_web_push_subscriptions`` table for Web Push.

Stores browser push endpoints and P-256 encryption keys in plaintext (no
per-category preferences). Each endpoint is unique and reassigned to the
current user on re-submission so a phone switching accounts stops receiving
the prior user's alerts. Each user keeps their newest 10 rows.

Revision ID: d092
Revises: d091
Create Date: 2026-12-22
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d092"
down_revision: str | None = "d091"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_web_push_subscriptions (
            id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id    TEXT NOT NULL,
            endpoint   TEXT NOT NULL UNIQUE,
            p256dh     TEXT NOT NULL,
            auth       TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dalton_web_push_subscriptions_user
            ON dalton_web_push_subscriptions (user_id, updated_at DESC, id DESC)
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP INDEX IF EXISTS idx_dalton_web_push_subscriptions_user")
    op.execute("DROP TABLE IF EXISTS dalton_web_push_subscriptions")
