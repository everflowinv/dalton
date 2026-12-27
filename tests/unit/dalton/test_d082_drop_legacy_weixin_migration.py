"""Unit tests for Dalton migration d082 and its read-only prod verification script."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

from src.dalton.migrations.versions import (
    d082_drop_legacy_weixin_single_account as d082,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
CHECK_SCRIPT = REPO_ROOT / "scripts/dalton/ops/prod/check_d082_legacy_weixin_readonly.py"


def test_d082_offline_upgrade_sql_order_keys_and_inflight_guard() -> None:
    """Offline Alembic SQL for d081:d082 sets lock_timeout before scrubbing inbound rows and DDL."""
    env = {**os.environ, "PYTHON_DOTENV_DISABLED": "1"}
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            "src/dalton/alembic.ini",
            "upgrade",
            "d081:d082",
            "--sql",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    sql = proc.stdout

    pos_update = sql.index("UPDATE dalton_channel_inbound_events")
    pos_lock = sql.index("SET LOCAL lock_timeout = '5s'")
    pos_drop_state = sql.index("DROP TABLE IF EXISTS dalton_channel_weixin_state")
    pos_drop_ctx = sql.index("DROP TABLE IF EXISTS dalton_channel_weixin_context_tokens")
    pos_del_ident = sql.index("DELETE FROM dalton_channel_identities WHERE platform = 'weixin'")
    pos_del_bind = sql.index("DELETE FROM dalton_channel_bind_codes WHERE platform = 'weixin'")
    pos_alter_ident = sql.index("ALTER TABLE dalton_channel_identities")

    assert pos_lock < pos_update < pos_drop_state < pos_drop_ctx
    assert pos_drop_ctx < pos_del_ident < pos_del_bind < pos_alter_ident
    assert "hitl_claimed" in d082.INFLIGHT_INBOUND_STATUSES

    for key in d082.RAW_PAYLOAD_TOP_LEVEL_DROP_KEYS:
        assert f"'{key}'" in sql
    for key in d082.RAW_PAYLOAD_MEDIA_DROP_KEYS:
        assert f"'{key}'" in sql
    for col in d082.LEGACY_IDENTITY_DROP_COLUMNS:
        assert f"DROP COLUMN IF EXISTS {col}" in sql
    for status in d082.INFLIGHT_INBOUND_STATUSES:
        assert f"'{status}'" in sql
    assert "fallback_pending" in sql
    assert "command_reply_pending" in sql
    assert "command_effect_status IS NOT DISTINCT FROM 'pending_cancel'" in sql
    assert "encrypted_weixin_media_meta IS NULL" in sql


def test_d082_downgrade_raises_runtime_error() -> None:
    with pytest.raises(
        RuntimeError,
        match=r"Legacy single-account WeChat tables and rows were permanently removed; "
        r"downgrading past this revision is unsupported\.",
    ):
        d082.downgrade()
