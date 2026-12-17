"""Dalton d086: add nullable ``notional_daily_cap_usd`` column to ``dalton_budget_config``.

Allows administrators to configure a per-user daily subscription notional spend
cap (at list price) alongside ``daily_cap_usd``. ``NULL`` means unlimited.

Revision ID: d086
Revises: d085
Create Date: 2026-12-17
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d086"
down_revision: str | None = "d085"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE dalton_budget_config
            ADD COLUMN IF NOT EXISTS notional_daily_cap_usd NUMERIC(12, 6) NULL
            CHECK (notional_daily_cap_usd >= 0)
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE dalton_budget_config
            DROP COLUMN IF EXISTS notional_daily_cap_usd
        """
    )
