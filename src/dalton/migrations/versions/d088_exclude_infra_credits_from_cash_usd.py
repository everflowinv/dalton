"""Dalton d088: exclude web search / fetch infrastructure credits from dalton_cash_usd.

Updates ``dalton_cash_usd(tu, total_credits, infra_credits, rate)`` so member
daily spend counts model spend only:

- ``per_call_costs`` branch: drops ``+ COALESCE(infra_credits, 0) / rate`` while
  preserving ``billing_type <> 'oauth'`` and ``credential_scope = 'team'``.
- ``ELSE`` branch: subtracts ``infra_credits`` from ``total_credits`` with a
  zero floor (``GREATEST(COALESCE(total_credits, 0) - COALESCE(infra_credits, 0), 0) / rate``).

Function signature is unchanged. Repeatable (idempotent) and reversible via
``downgrade()`` back to the ``d087`` definition.

Revision ID: d088
Revises: d087
Create Date: 2026-12-18
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d088"
down_revision: str | None = "d087"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DALTON_CASH_USD_D088_SQL = """
CREATE OR REPLACE FUNCTION dalton_cash_usd(
    tu JSONB,
    total_credits NUMERIC,
    infra_credits NUMERIC,
    rate NUMERIC
)
RETURNS NUMERIC LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE
    WHEN tu IS NOT NULL AND jsonb_typeof(tu->'per_call_costs') = 'array' THEN
      COALESCE((
        SELECT SUM((c->>'cost')::numeric)
        FROM jsonb_array_elements(tu->'per_call_costs') c
        WHERE COALESCE(c->>'billing_type', 'platform') <> 'oauth'
          AND COALESCE(c->>'credential_scope', 'team') = 'team'
      ), 0)
    ELSE GREATEST(COALESCE(total_credits, 0) - COALESCE(infra_credits, 0), 0) / rate
  END
$$;
"""

_DALTON_CASH_USD_D087_SQL = """
CREATE OR REPLACE FUNCTION dalton_cash_usd(
    tu JSONB,
    total_credits NUMERIC,
    infra_credits NUMERIC,
    rate NUMERIC
)
RETURNS NUMERIC LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE
    WHEN tu IS NOT NULL AND jsonb_typeof(tu->'per_call_costs') = 'array' THEN
      COALESCE((
        SELECT SUM((c->>'cost')::numeric)
        FROM jsonb_array_elements(tu->'per_call_costs') c
        WHERE COALESCE(c->>'billing_type', 'platform') <> 'oauth'
          AND COALESCE(c->>'credential_scope', 'team') = 'team'
      ), 0)
      + COALESCE(infra_credits, 0) / rate
    ELSE COALESCE(total_credits, 0) / rate
  END
$$;
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(_DALTON_CASH_USD_D088_SQL)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(_DALTON_CASH_USD_D087_SQL)
