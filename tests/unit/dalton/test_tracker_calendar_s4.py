"""Unit tests for caller token signing, purge handler registration, and mail migration probe.

All test doubles use ``create_autospec``.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from harness.agent.tools.code_execution import _bound_caller_identity
from src.dalton.sandbox_caller_identity import (
    caller_env,
    sign_caller_token,
    verify_caller_token,
)
from src.dalton.services import integration_background as _integration_bg  # noqa: F401
from src.dalton.services.integration_data_purge import get_tracker_purge_handler

REPO_ROOT = Path(__file__).resolve().parents[3]

USER_ID = "991a99ad-8ff2-4bd8-bf08-e5963a248798"
AUTO_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
EXEC_ID = "12345678-1234-1234-1234-1234567890ab"
RUN_ID = "87654321-4321-4321-4321-ba0987654321"
WS_ID = "ws-tracker-1"
THREAD_ID = "thread-tracker-1"
BRIDGE_TOKEN = "bridge-admin-secret-s4"




# ---------------------------------------------------------------------------
# 1. Caller identity signing & _bound_caller_identity hook
# ---------------------------------------------------------------------------


def test_caller_token_signs_and_verifies_execution_triplet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", BRIDGE_TOKEN)
    config = {
        "configurable": {
            "user_id": USER_ID,
            "workspace_id": WS_ID,
            "thread_id": THREAD_ID,
            "run_id": RUN_ID,
            "turn_origin_automation_id": AUTO_ID,
            "automation_execution_id": EXEC_ID,
            "turn_time_limit": 300,
        }
    }
    with _bound_caller_identity(config, "fallback-thread"):
        env = caller_env()
    token = env["DALTON_CALLER_TOKEN"]
    verified = verify_caller_token(token, admin_token=BRIDGE_TOKEN)
    assert verified == {
        "user": USER_ID,
        "workspace": WS_ID,
        "thread": THREAD_ID,
        "run_origin": "automation",
        "run_id": RUN_ID,
        "turn_origin_automation_id": AUTO_ID,
        "automation_execution_id": EXEC_ID,
        "tier": "external",
        "quota_user": USER_ID,
        "quota_tier": "external",
    }


def test_caller_token_rejects_forged_expired_and_tampered_run_id() -> None:
    now = 1_800_000_000
    valid = sign_caller_token(
        {
            "user": USER_ID,
            "workspace": WS_ID,
            "thread": THREAD_ID,
            "run_origin": "automation",
            "run_id": RUN_ID,
            "turn_origin_automation_id": AUTO_ID,
            "automation_execution_id": EXEC_ID,
        },
        exp=now + 60,
        admin_token=BRIDGE_TOKEN,
    )
    assert valid is not None
    assert verify_caller_token(valid, admin_token="wrong-secret", now_ts=now) is None
    assert verify_caller_token(valid, admin_token=BRIDGE_TOKEN, now_ts=now + 120) is None

    payload_b64, sig_b64 = valid.split(".")
    raw = json.loads(
        base64.urlsafe_b64decode(payload_b64 + "=" * ((4 - len(payload_b64) % 4) % 4))
    )
    raw["run_id"] = "99999999-9999-9999-9999-999999999999"
    mutated = (
        base64.urlsafe_b64encode(
            json.dumps(raw, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        .rstrip(b"=")
        .decode("ascii")
    )
    assert verify_caller_token(f"{mutated}.{sig_b64}", admin_token=BRIDGE_TOKEN, now_ts=now) is None


def test_batch1_registers_no_tracker_purge_handler() -> None:
    """Keeps manual cleanup ledger flag convention (no registered auto-purge handler)."""
    assert get_tracker_purge_handler() is None


# ---------------------------------------------------------------------------
# 2. Ops probe: mail drain & mail-shadow-streak (calendar subcommands retired)
# ---------------------------------------------------------------------------












