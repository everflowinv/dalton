"""Unit tests for caller token signing, purge handler registration, and mail migration probe.

All test doubles use ``create_autospec``.
"""

from __future__ import annotations

import base64
import fcntl
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any
from unittest.mock import create_autospec

from psycopg_pool import AsyncConnectionPool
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


def _load_probe_module() -> Any:
    mod_name = "gws_migration_probe_under_test"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    probe_path = REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "gws_migration_probe.py"
    spec = importlib.util.spec_from_file_location(mod_name, probe_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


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


def test_probe_parser_exposes_mail_drain_and_mail_shadow_streak_only() -> None:
    probe = _load_probe_module()
    parser = probe.build_parser()
    subparsers_actions = [
        action for action in parser._actions if hasattr(action, "choices") and isinstance(action.choices, dict)
    ]
    assert len(subparsers_actions) == 1
    assert set(subparsers_actions[0].choices.keys()) == {
        "drain",
        "mail-shadow-streak",
    }
    with pytest.raises(SystemExit):
        parser.parse_args(["drain", "--target", "calendar"])


def test_probe_extract_database_name_parses_libpq_and_query_override() -> None:
    probe = _load_probe_module()
    assert (
        probe.extract_database_name("postgresql://u:p@localhost:5432/langalpha_test?dbname=langalpha")
        == "langalpha"
    )
    assert probe.extract_database_name("host=localhost dbname=langalpha_test") == "langalpha_test"


@pytest.mark.asyncio
async def test_probe_open_db_pool_opens_and_closes_when_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.server.database import pool as db_pool

    probe = _load_probe_module()
    fake_pool = create_autospec(AsyncConnectionPool, instance=True)
    fake_pool.closed = True
    monkeypatch.setattr(
        db_pool,
        "get_or_create_pool",
        create_autospec(db_pool.get_or_create_pool, return_value=fake_pool),
    )

    async with probe.open_probe_db_pool() as yielded:
        assert yielded is fake_pool
        assert fake_pool.open.await_count == 1
        assert fake_pool.close.await_count == 0
    assert fake_pool.close.await_count == 1


@pytest.mark.asyncio
async def test_probe_drain_handles_mail_timeout() -> None:
    probe = _load_probe_module()

    async def _one(_ids: list[str]) -> int:
        return 1

    def _no_locks(_root: Any) -> list[str]:
        return []

    code_to, body_to = await probe.run_drain(
        target="mail",
        automation_ids=[AUTO_ID],
        wait_seconds=0,
        poll_interval=0.05,
        count_running_fn=create_autospec(_one, side_effect=_one),
        check_locks_fn=create_autospec(_no_locks, side_effect=_no_locks),
    )
    assert code_to == 2
    assert body_to["drained"] is False
    assert body_to["running_count"] == 1


@pytest.mark.asyncio
async def test_probe_drain_mail_checks_prepare_and_execution_locks_and_fails_on_unreadable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = _load_probe_module()
    state_root = tmp_path / "md-state"
    locks_dir = state_root / "locks"
    locks_dir.mkdir(parents=True)

    research_home = tmp_path / "research-home"
    (research_home / "state" / "research-images").mkdir(parents=True)
    host_env = tmp_path / "research-host.env"
    host_env.write_text(f"DALTON_RESEARCH_HOME={research_home}\n", encoding="utf-8")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_ENV_FILE", str(host_env))
    monkeypatch.delenv("DALTON_RESEARCH_HOME", raising=False)
    monkeypatch.delenv("DALTON_MARKET_DIGEST_PREPARE_CONFIG", raising=False)
    monkeypatch.delenv("DALTON_MARKET_DIGEST_STATE_ROOT", raising=False)

    prepare_cfg = tmp_path / "market-digest-prepare.json"
    prepare_cfg.write_text(json.dumps({"state_root": str(state_root)}), encoding="utf-8")

    async def _zero(_ids: list[str]) -> int:
        return 0

    zero_mock = create_autospec(_zero, side_effect=_zero)

    am_lock = locks_dir / "prepare_AM.lock"
    am_lock.write_text("", encoding="utf-8")
    with open(am_lock, "r+b") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            code_am, body_am = await probe.run_drain(
                target="mail",
                automation_ids=[AUTO_ID],
                wait_seconds=0,
                poll_interval=0.05,
                prepare_config_path=prepare_cfg,
                count_running_fn=zero_mock,
            )
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    assert code_am == 2
    assert "locks/prepare_AM.lock" in body_am["active_locks"]

    exec_lock = locks_dir / f"execution_{EXEC_ID}.lock"
    exec_lock.write_text("", encoding="utf-8")
    with open(exec_lock, "r+b") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            code_ex, body_ex = await probe.run_drain(
                target="mail",
                automation_ids=[AUTO_ID],
                wait_seconds=0,
                poll_interval=0.05,
                prepare_config_path=prepare_cfg,
                count_running_fn=zero_mock,
            )
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    assert code_ex == 2
    assert f"locks/execution_{EXEC_ID}.lock" in body_ex["active_locks"]

    code_ok, body_ok = await probe.run_drain(
        target="mail",
        automation_ids=[AUTO_ID],
        wait_seconds=0,
        poll_interval=0.05,
        prepare_config_path=prepare_cfg,
        count_running_fn=zero_mock,
    )
    assert code_ok == 0
    assert body_ok["drained"] is True

    bad_link = locks_dir / "prepare_PM.lock"
    bad_link.symlink_to(tmp_path / "nonexistent")
    code_bad, body_bad = await probe.run_drain(
        target="mail",
        automation_ids=[AUTO_ID],
        wait_seconds=0,
        poll_interval=0.05,
        prepare_config_path=prepare_cfg,
        count_running_fn=zero_mock,
    )
    assert code_bad == 1
    assert body_bad["ok"] is False
    bad_link.unlink()

    am_lock.chmod(0o000)
    try:
        code_perm, body_perm = await probe.run_drain(
            target="mail",
            automation_ids=[AUTO_ID],
            wait_seconds=0,
            poll_interval=0.05,
            prepare_config_path=prepare_cfg,
            count_running_fn=zero_mock,
        )
    finally:
        am_lock.chmod(0o600)
    assert code_perm == 1
    assert body_perm["ok"] is False


@pytest.mark.asyncio
async def test_probe_drain_mail_resolves_both_prepare_and_worker_locks_from_research_host_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running ``drain --target mail`` resolves BOTH prepare state_root and DALTON_RESEARCH_HOME
    from ``research-host.env`` (and ignores legacy ``DALTON_BRIDGE_ENV_FILE`` / ``--bridge-env-file``).
    """
    probe = _load_probe_module()
    state_root = tmp_path / "md-state"
    locks_dir = state_root / "locks"
    locks_dir.mkdir(parents=True)
    am_lock = locks_dir / "prepare_AM.lock"
    am_lock.write_text("", encoding="utf-8")

    prepare_cfg = tmp_path / "market-digest-prepare.json"
    prepare_cfg.write_text(json.dumps({"state_root": str(state_root)}), encoding="utf-8")

    research_home = tmp_path / "host-research-home"
    images_dir = research_home / "state" / "research-images"
    images_dir.mkdir(parents=True)
    worker_lock = images_dir / "worker.lock"
    worker_lock.write_text("", encoding="utf-8")

    host_env = tmp_path / "research-host.env"
    host_env.write_text(
        f"DALTON_MARKET_DIGEST_PREPARE_CONFIG={prepare_cfg}\n"
        f"DALTON_RESEARCH_HOME={research_home}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DALTON_RESEARCH_HOST_ENV_FILE", str(host_env))
    monkeypatch.delenv("DALTON_RESEARCH_HOME", raising=False)
    monkeypatch.delenv("DALTON_MARKET_DIGEST_PREPARE_CONFIG", raising=False)
    monkeypatch.delenv("DALTON_MARKET_DIGEST_STATE_ROOT", raising=False)

    parser = probe.build_parser()
    parsed_drain = parser.parse_args(["drain", "--target", "mail", "--host-env-file", str(host_env)])
    assert parsed_drain.host_env_file == str(host_env)
    parsed_streak = parser.parse_args(["mail-shadow-streak", "--host-env-file", str(host_env)])
    assert parsed_streak.host_env_file == str(host_env)
    with pytest.raises(SystemExit):
        parser.parse_args(["drain", "--target", "mail", "--bridge-env-file", str(host_env)])
    with pytest.raises(SystemExit):
        parser.parse_args(["mail-shadow-streak", "--bridge-env-file", str(host_env)])

    async def _zero(_ids: list[str]) -> int:
        return 0

    zero_mock = create_autospec(_zero, side_effect=_zero)

    with open(am_lock, "r+b") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            code_prep, body_prep = await probe.run_drain(
                target="mail",
                automation_ids=[AUTO_ID],
                wait_seconds=0,
                poll_interval=0.05,
                count_running_fn=zero_mock,
            )
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    assert code_prep == 2
    assert "locks/prepare_AM.lock" in body_prep["active_locks"]

    with open(worker_lock, "r+b") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            code_worker, body_worker = await probe.run_drain(
                target="mail",
                automation_ids=[AUTO_ID],
                wait_seconds=0,
                poll_interval=0.05,
                count_running_fn=zero_mock,
            )
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    assert code_worker == 2
    assert "state/research-images/worker.lock" in body_worker["active_locks"]

    code_ok, body_ok = await probe.run_drain(
        target="mail",
        automation_ids=[AUTO_ID],
        wait_seconds=0,
        poll_interval=0.05,
        count_running_fn=zero_mock,
    )
    assert code_ok == 0
    assert body_ok["drained"] is True
