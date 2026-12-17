"""Dalton d087: schema preparation for personal model credentials.

Adds schema primitives needed for per-member personal API keys, personal OAuth
subscriptions, personal daily API spend caps, and per-call/per-attempt
``credential_scope`` accounting — with defaults that preserve 100% ``'team'``
semantics for all existing rows and callers:

- ``dalton_budget_config.personal_api_daily_cap_usd`` (nullable ``NUMERIC(12, 6)``, ``>= 0``)
- ``dalton_llm_journal.credential_scope`` (``TEXT NOT NULL DEFAULT 'team'``)
- ``dalton_llm_journal_attempts.credential_scope`` (``TEXT NOT NULL DEFAULT 'team'``)
- Updates ``dalton_cash_usd(...)`` to exclude ``credential_scope = 'personal'``
  entries from team cash spend (existing entries without ``credential_scope``
  coalesce to ``'team'``).
- Adds ``dalton_personal_api_usd(tu JSONB)`` to sum priced personal BYOK spend
  from ``conversation_usages.token_usage->'per_call_costs'``.

Repeatable (idempotent) and cleanly reversible via ``downgrade()``.

Revision ID: d087
Revises: d086
Create Date: 2026-12-17
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d087"
down_revision: str | None = "d086"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DALTON_CASH_USD_V2_SQL = """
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

_DALTON_CASH_USD_D007_SQL = """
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
      ), 0)
      + COALESCE(infra_credits, 0) / rate
    ELSE COALESCE(total_credits, 0) / rate
  END
$$;
"""

_DALTON_PERSONAL_API_USD_SQL = """
CREATE OR REPLACE FUNCTION dalton_personal_api_usd(
    tu JSONB
)
RETURNS NUMERIC LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE
    WHEN tu IS NOT NULL AND jsonb_typeof(tu->'per_call_costs') = 'array' THEN
      COALESCE((
        SELECT SUM(COALESCE(NULLIF(c->>'cost', '')::numeric, 0))
        FROM jsonb_array_elements(tu->'per_call_costs') c
        WHERE COALESCE(c->>'billing_type', '') = 'byok'
          AND COALESCE(c->>'credential_scope', 'team') = 'personal'
          AND COALESCE(LOWER(c->>'unpriced'), 'false') <> 'true'
          AND NOT COALESCE(c @> '{"pricing_failed": true}'::jsonb, FALSE)
      ), 0)
    ELSE 0
  END
$$;
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE dalton_budget_config
            ADD COLUMN IF NOT EXISTS personal_api_daily_cap_usd NUMERIC(12, 6) NULL
            CHECK (personal_api_daily_cap_usd >= 0)
        """
    )
    op.execute(
        """
        ALTER TABLE dalton_llm_journal
            ADD COLUMN IF NOT EXISTS credential_scope TEXT NOT NULL DEFAULT 'team'
            CHECK (credential_scope IN ('team', 'personal'))
        """
    )
    op.execute(
        """
        ALTER TABLE dalton_llm_journal_attempts
            ADD COLUMN IF NOT EXISTS credential_scope TEXT NOT NULL DEFAULT 'team'
            CHECK (credential_scope IN ('team', 'personal'))
        """
    )
    op.execute(_DALTON_CASH_USD_V2_SQL)
    op.execute(_DALTON_PERSONAL_API_USD_SQL)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP FUNCTION IF EXISTS dalton_personal_api_usd(JSONB)")
    op.execute(_DALTON_CASH_USD_D007_SQL)
    op.execute(
        """
        ALTER TABLE dalton_llm_journal_attempts
            DROP COLUMN IF EXISTS credential_scope
        """
    )
    op.execute(
        """
        ALTER TABLE dalton_llm_journal
            DROP COLUMN IF EXISTS credential_scope
        """
    )
    op.execute(
        """
        ALTER TABLE dalton_budget_config
            DROP COLUMN IF EXISTS personal_api_daily_cap_usd
        """
    )
