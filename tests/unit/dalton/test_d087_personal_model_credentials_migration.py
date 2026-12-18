"""Offline SQL & Alembic head tests for Dalton migration d087 (personal model credentials schema)."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[3]


def _alembic(*args: str) -> str:
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "src/dalton/alembic.ini", *args],
        cwd=str(REPO_ROOT),
        env={**os.environ, "PYTHON_DOTENV_DISABLED": "1"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc.stdout


def test_d087_personal_model_credentials_upgrade_and_downgrade_sql() -> None:
    up = _alembic("upgrade", "d086:d087", "--sql")
    assert "SET LOCAL lock_timeout = '5s'" in up
    assert "ALTER TABLE dalton_budget_config" in up
    assert "ADD COLUMN IF NOT EXISTS personal_api_daily_cap_usd NUMERIC(12, 6) NULL" in up
    assert "CHECK (personal_api_daily_cap_usd >= 0)" in up
    assert "ALTER TABLE dalton_llm_journal" in up
    assert "ALTER TABLE dalton_llm_journal_attempts" in up
    assert "ADD COLUMN IF NOT EXISTS credential_scope TEXT NOT NULL DEFAULT 'team'" in up
    assert "CHECK (credential_scope IN ('team', 'personal'))" in up
    assert "CREATE OR REPLACE FUNCTION dalton_cash_usd(" in up
    assert "COALESCE(c->>'credential_scope', 'team') = 'team'" in up
    assert "CREATE OR REPLACE FUNCTION dalton_personal_api_usd(" in up
    assert "COALESCE(c->>'billing_type', '') = 'byok'" in up
    assert "COALESCE(c->>'credential_scope', 'team') = 'personal'" in up

    down = _alembic("downgrade", "d087:d086", "--sql")
    assert "SET LOCAL lock_timeout = '5s'" in down
    assert "DROP FUNCTION IF EXISTS dalton_personal_api_usd(JSONB)" in down
    assert "CREATE OR REPLACE FUNCTION dalton_cash_usd(" in down
    assert "credential_scope" in down  # dropped from journal tables
    assert "DROP COLUMN IF EXISTS credential_scope" in down
    assert "DROP COLUMN IF EXISTS personal_api_daily_cap_usd" in down
    # Restored d007 dalton_cash_usd no longer filters on credential_scope
    cash_fn_section = down.split("CREATE OR REPLACE FUNCTION dalton_cash_usd(")[1].split("$$;")[0]
    assert "credential_scope" not in cash_fn_section


# d088 reuses this file's Alembic helper; the single-head check lives in test_sync15b_guards.py.
def test_d088_exclude_infra_credits_upgrade_and_downgrade_sql() -> None:
    up = _alembic("upgrade", "d087:d088", "--sql")
    assert "SET LOCAL lock_timeout = '5s'" in up
    assert "CREATE OR REPLACE FUNCTION dalton_cash_usd(" in up
    up_fn = up.split("CREATE OR REPLACE FUNCTION dalton_cash_usd(")[1].split("$$;")[0]
    assert "COALESCE(c->>'billing_type', 'platform') <> 'oauth'" in up_fn
    assert "COALESCE(c->>'credential_scope', 'team') = 'team'" in up_fn
    assert "+ COALESCE(infra_credits, 0) / rate" not in up_fn
    assert "ELSE GREATEST(COALESCE(total_credits, 0) - COALESCE(infra_credits, 0), 0) / rate" in up_fn

    down = _alembic("downgrade", "d088:d087", "--sql")
    assert "SET LOCAL lock_timeout = '5s'" in down
    assert "CREATE OR REPLACE FUNCTION dalton_cash_usd(" in down
    down_fn = down.split("CREATE OR REPLACE FUNCTION dalton_cash_usd(")[1].split("$$;")[0]
    assert "COALESCE(c->>'billing_type', 'platform') <> 'oauth'" in down_fn
    assert "COALESCE(c->>'credential_scope', 'team') = 'team'" in down_fn
    assert "+ COALESCE(infra_credits, 0) / rate" in down_fn
    assert "ELSE COALESCE(total_credits, 0) / rate" in down_fn
