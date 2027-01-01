"""Unit tests for computer CLI Step 1 server-side guards (docs/dalton/design/computer-cli.md §3.2, §4)."""

from __future__ import annotations

import datetime as dt
import hashlib
import inspect
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from src.dalton import colleague_outbound_guard, computer_cli_guard
from src.dalton.automations import stop_notice_guard
from src.dalton.capabilities import CapabilityId, effective_capabilities, has_capability
from src.dalton.database import company_automations as company_auto_db
from src.dalton.profile import DeploymentProfile
from src.dalton.services import company_automations as company_auto_svc
from src.dalton.services import personal_integration_guard as pi_guard
from src.server.auth import computer_token_core as core
from src.server.database import (
    agent_messages as agent_messages_db,
    automation as automation_db,
    automation_executions as automation_exec_db,
    computer as computer_db,
    computer_cli_tokens as cli_tokens_db,
    pool,
    workspace as workspace_db,
)
from src.server.database.conversation import threads_read
from src.server.database.runs import restart_resume as rr_db, subagent_runs as sr_db
from src.server.dependencies.principal import _CLI_CALL, CliCall, Principal
from src.server.services import cli_tokens
from src.server.services.livefs import cache as livefs_cache
from src.server.services.report_back import restart as restart_mod
from src.server.services.subagent_run_coordinator import (
    SubagentRunCoordinator,
    TaskRunRejected,
)
from tests.unit.server.thread_rows import thread_row

COMP_ID = "c0ffee00-0000-4000-8000-000000000011"
WS_ID = "11111111-1111-4111-8111-111111111111"
WS_FOREIGN_ID = "22222222-2222-4222-8222-222222222222"
THREAD_ID = "33333333-3333-4333-8333-333333333333"
TARGET_THREAD_ID = "44444444-4444-4444-8444-444444444444"
RUN_ID = "55555555-5555-4555-8555-555555555555"
AUTO_ID = "66666666-6666-4666-8666-666666666666"
PRIVATE_THREAD_ID = "77777777-7777-4777-8777-777777777777"
OWNER = "owner-user-a"
COLLEAGUE = "colleague-user-b"


async def _write_token_spec(_payload: dict) -> bool:
    return False


class _FakeCursor:
    def __init__(self, *, fetchone=None, fetchall=None, rowcount=1):
        self.executed: list[tuple[str, tuple | dict]] = []
        self._fetchone = fetchone
        self._fetchall = fetchall if fetchall is not None else []
        self.rowcount = rowcount

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, sql: str, params=()):
        self.executed.append((sql, params))

    async def fetchone(self):
        return self._fetchone() if callable(self._fetchone) else self._fetchone

    async def fetchall(self):
        return self._fetchall() if callable(self._fetchall) else self._fetchall


class _FakeConn:
    def __init__(self, cur: _FakeCursor):
        self.cur = cur
        self.executed: list[tuple[str, tuple | dict]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def cursor(self, **_kwargs):
        return self.cur

    async def execute(self, sql: str, params=()):
        self.executed.append((sql, params))
        return SimpleNamespace(rowcount=self.cur.rowcount)


def _patch_pool(monkeypatch: pytest.MonkeyPatch, target_mod, conn: _FakeConn) -> None:
    @asynccontextmanager
    async def _get_conn(*_args, **_kwargs):
        yield conn

    if hasattr(target_mod, "get_db_connection"):
        monkeypatch.setattr(target_mod, "get_db_connection", _get_conn)
    if hasattr(target_mod, "pool"):
        fake_pool = create_autospec(pool, instance=False)
        fake_pool.get_db_connection = _get_conn
        monkeypatch.setattr(target_mod, "pool", fake_pool)


def _make_request(*, principal: Principal, call: CliCall | None = None, path_params=None, query="") -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/test",
        "query_string": query.encode(),
        "headers": [],
        "path_params": dict(path_params or {}),
        "state": {_CLI_CALL: call} if call is not None else {},
    }
    return Request(scope)


def _count_positional(sql: str) -> int:
    return sql.replace("%%", "").count("%s")


# -- Item 1 (R1): Capability registration (default off in both profiles) -----


def test_computer_cli_capability_defaults_on_in_both_profiles() -> None:
    assert CapabilityId.COMPUTER_CLI.value == "computer_cli"
    everflow_caps = effective_capabilities(
        profile=DeploymentProfile.EVERFLOW, environ={}, yaml_capabilities={}
    )
    core_caps = effective_capabilities(
        profile=DeploymentProfile.CORE, environ={}, yaml_capabilities={}
    )
    assert CapabilityId.COMPUTER_CLI in everflow_caps
    assert CapabilityId.COMPUTER_CLI in core_caps

    disabled_caps = effective_capabilities(
        profile=DeploymentProfile.CORE,
        environ={"DALTON_CAP_COMPUTER_CLI": "false"},
        yaml_capabilities={},
    )
    assert not has_capability(CapabilityId.COMPUTER_CLI, capabilities=disabled_caps)


# -- Item 2 (R1) + Item 4/5 (R2): invalidation_client, in-place expiry, ------
# -- thin upstream hook, no cli_computer revocation --------------------------


def test_cli_tokens_kind_reuses_livefs_invalidation_client() -> None:
    assert cli_tokens.KIND.invalidation_client is livefs_cache.invalidation_client


def test_revoke_for_subagent_run_has_no_cli_computer_param() -> None:
    sig = inspect.signature(computer_cli_guard.revoke_for_subagent_run)
    assert "cli_computer" not in sig.parameters


@pytest.mark.asyncio
async def test_expire_in_place_and_expire_if_digest_sql_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _FakeConn(_FakeCursor())
    _patch_pool(monkeypatch, computer_cli_guard, conn)

    await computer_cli_guard.expire_in_place(COMP_ID)
    digest = hashlib.sha256(b"tok-1").digest()
    await computer_cli_guard.expire_if_digest(COMP_ID, digest)

    assert len(conn.executed) == 2
    sql_all, params_all = conn.executed[0]
    sql_dig, params_dig = conn.executed[1]

    assert sql_all.startswith("UPDATE computer_cli_tokens SET ")
    assert "DELETE" not in sql_all
    assert "expires_at = 'epoch'" in sql_all
    assert "updated_at = 'epoch'" in sql_all
    assert "prev_token_sha256 = NULL" in sql_all
    assert "prev_expires_at = NULL" in sql_all
    assert "held_by = NULL" in sql_all
    assert "attempted_at" not in sql_all
    assert params_all == (COMP_ID,)

    # Digest expiry handles both current slot and rotated prev_token_sha256 slot,
    # expiring only whichever slot matched, keeping row and attempted_at intact.
    assert "DELETE" not in sql_dig
    assert "attempted_at" not in sql_dig
    assert "token_sha256 = %(digest)s OR prev_token_sha256 = %(digest)s" in sql_dig
    assert "CASE WHEN token_sha256 = %(digest)s THEN 'epoch' ELSE expires_at END" in sql_dig
    assert params_dig == {"computer_id": COMP_ID, "digest": digest}


@pytest.mark.asyncio
async def test_revocation_entries_are_noop_when_computer_cli_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DALTON_CAP_COMPUTER_CLI", "false")
    revoke_spy = create_autospec(core.revoke)
    check_spy = create_autospec(colleague_outbound_guard.computer_has_active_cross_user_run)
    monkeypatch.setattr(core, "revoke", revoke_spy)
    monkeypatch.setattr(computer_cli_guard, "computer_has_active_cross_user_run", check_spy)

    await computer_cli_guard.revoke_for_colleague_turn(workspace_id=WS_ID, is_colleague_turn=True)
    await computer_cli_guard.revoke_for_subagent_run(
        thread_id=THREAD_ID, run_row={"user_id": COLLEAGUE}
    )
    aborted = await computer_cli_guard.abort_mint_if_cross_user_run(
        computer_id=COMP_ID, owner_user_id=OWNER, token=f"lac1.{COMP_ID}.abc"
    )
    assert aborted is False
    revoke_spy.assert_not_called()
    check_spy.assert_not_called()


@pytest.mark.asyncio
async def test_colleague_turn_revocation_failure_blocks_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DALTON_CAP_COMPUTER_CLI", "true")
    monkeypatch.setattr(
        workspace_db,
        "get_workspace",
        create_autospec(workspace_db.get_workspace, return_value={"computer_id": COMP_ID}),
    )
    monkeypatch.setattr(
        core,
        "revoke",
        create_autospec(core.revoke, side_effect=core.RevocationPending(COMP_ID)),
    )

    with pytest.raises(core.RevocationPending):
        await computer_cli_guard.revoke_for_colleague_turn(
            workspace_id=WS_ID, is_colleague_turn=True
        )


@pytest.mark.asyncio
async def test_subagent_revocation_failure_settles_row_and_rejects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DALTON_CAP_COMPUTER_CLI", "true")
    cur = _FakeCursor(fetchone=(OWNER, COMP_ID))
    _patch_pool(monkeypatch, computer_cli_guard, _FakeConn(cur))
    monkeypatch.setattr(
        core,
        "revoke",
        create_autospec(core.revoke, side_effect=core.RevocationPending(COMP_ID)),
    )

    fake_start = create_autospec(
        sr_db.start_task_run,
        return_value={"task_run_id": RUN_ID, "user_id": COLLEAGUE},
    )
    fake_finalize = create_autospec(sr_db.finalize_task_run_idempotent, return_value=True)
    monkeypatch.setattr(sr_db, "start_task_run", fake_start)
    monkeypatch.setattr(sr_db, "finalize_task_run_idempotent", fake_finalize)

    coord = SubagentRunCoordinator(THREAD_ID)
    append_spy = create_autospec(coord._append_v2_frame)
    delivered_spy = create_autospec(coord._mark_delivered_quietly)
    monkeypatch.setattr(coord, "_append_v2_frame", append_spy)
    monkeypatch.setattr(coord, "_mark_delivered_quietly", delivered_spy)

    with pytest.raises(TaskRunRejected, match="computer CLI token revocation failed"):
        await coord.start_task_run(
            task_id="task-1",
            cause="launch",
            description="cross-user task",
            subagent_type="general-purpose",
        )

    fake_finalize.assert_awaited_once()
    kwargs = fake_finalize.call_args.kwargs
    assert kwargs["status"] == "error"
    assert kwargs["failure"]["error_type"] == "cli_token_revocation_failed"
    delivered_spy.assert_awaited_once()
    append_spy.assert_not_called()


# -- Item 3 (R1): keep() post-mint check & command_runs branch ---------------


@pytest.mark.asyncio
async def test_keep_post_mint_expires_only_own_digest_and_skips_write(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DALTON_CAP_COMPUTER_CLI", "true")

    minted_token = f"lac1.{COMP_ID}.fresh-secret"
    expected_digest = hashlib.sha256(b"fresh-secret").digest()

    db_stub = create_autospec(cli_tokens_db)
    db_stub.current.return_value = cli_tokens_db.TokenRow()
    monkeypatch.setattr(cli_tokens, "db", db_stub)
    monkeypatch.setattr(
        "src.server.services.egress.reachability.effective_relay_base_url",
        lambda _provider: "https://relay.example",
    )
    now = dt.datetime.now(dt.UTC)
    monkeypatch.setattr(
        core,
        "mint",
        create_autospec(core.mint, return_value=core.Minted(minted_token, now, now)),
    )
    monkeypatch.setattr(
        computer_cli_guard,
        "computer_has_active_cross_user_run",
        create_autospec(
            colleague_outbound_guard.computer_has_active_cross_user_run,
            return_value=True,
        ),
    )

    captured_digests: list[tuple[str, bytes]] = []

    async def _fake_revoke(_kind, _cid, delete_fn):
        await delete_fn()

    monkeypatch.setattr(core, "revoke", _fake_revoke)

    async def _fake_expire_if_digest(cid: str, dig: bytes) -> None:
        captured_digests.append((cid, dig))

    expire_in_place_spy = create_autospec(computer_cli_guard.expire_in_place)
    monkeypatch.setattr(computer_cli_guard, "expire_if_digest", _fake_expire_if_digest)
    monkeypatch.setattr(computer_cli_guard, "expire_in_place", expire_in_place_spy)
    write_spy = create_autospec(_write_token_spec, return_value=True)

    result = await cli_tokens.keep(COMP_ID, OWNER, "sbx-1", "docker", write_spy)
    assert result is False
    write_spy.assert_not_called()
    assert captured_digests == [(COMP_ID, expected_digest)]
    expire_in_place_spy.assert_not_called()


@pytest.mark.asyncio
async def test_computer_has_active_cross_user_run_checks_command_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    cur = _FakeCursor(fetchone=(True,))
    _patch_pool(monkeypatch, colleague_outbound_guard, _FakeConn(cur))

    active = await colleague_outbound_guard.computer_has_active_cross_user_run(COMP_ID, OWNER)
    assert active is True
    sql, params = cur.executed[0]
    assert "FROM command_runs cr" in sql
    assert "cr.computer_id = %s" in sql
    assert "cr.status = 'running'" in sql
    assert "cr.user_id <> ''" in sql
    assert "cr.user_id <> %s" in sql
    assert params == (COMP_ID, OWNER, COMP_ID, OWNER, COMP_ID, OWNER)


# -- Item 4 (R1) + Item 1 (R2): Restart resume identity -----


@pytest.mark.asyncio
async def test_restart_resume_uses_run_user_id_for_post_graph_colleague_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    state = {
        "user_id": OWNER,
        "sender_id": COLLEAGUE,
        "cancel_requested_at": None,
        "workspace_id": WS_ID,
        "no_turn": False,
        "latest_run_id": RUN_ID,
        "status": "cancelled",
        "metadata": {"restart_interrupted": True},
        "created_at": None,
        "resumes_lost_computer": False,
    }
    monkeypatch.setattr(
        rr_db, "read_resume_state", create_autospec(rr_db.read_resume_state, return_value=state)
    )
    monkeypatch.setattr(
        rr_db, "list_restart_stopped_tasks", create_autospec(rr_db.list_restart_stopped_tasks, return_value=[])
    )
    monkeypatch.setattr(
        restart_mod, "waits_on_user", create_autospec(restart_mod.waits_on_user, return_value=False)
    )
    monkeypatch.setattr(restart_mod, "is_restart_interrupted", lambda _s: True)
    monkeypatch.setattr(
        "src.server.services.runs.pending_input.read_pending_input", lambda _s: None
    )

    verdict = await restart_mod.resume_verdict(
        {"conversation_thread_id": THREAD_ID, "payload": {"run_id": RUN_ID}}
    )
    assert isinstance(verdict, restart_mod.OwedResume)
    assert verdict.retry_run_id is None
    assert verdict.user_id == COLLEAGUE


# -- Item 5 (R1) + Item 2/6 (R2): Read boundary, automation detail/history, --
# -- last_execution, SQL deduplication ---------------------------------------


def test_computer_token_workspace_thread_sql_has_no_duplicate_personal_predicate() -> None:
    sql = computer_cli_guard.computer_token_workspace_thread_sql("t", "%s")
    assert sql.count("has_personal_integration_data") == 1


@pytest.mark.asyncio
async def test_enforce_computer_token_boundary_reuses_sql_predicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cur = _FakeCursor(fetchone=(OWNER, False))
    _patch_pool(monkeypatch, computer_cli_guard, _FakeConn(cur))

    with pytest.raises(HTTPException) as exc:
        await computer_cli_guard.enforce_computer_token_boundary(OWNER, thread_id=THREAD_ID)
    assert exc.value.status_code == 404
    sql, params = cur.executed[0]
    assert computer_cli_guard.computer_token_thread_sql("t", "w", "%s") in sql
    assert params == (OWNER, OWNER, THREAD_ID)


@pytest.mark.asyncio
async def test_enforce_computer_token_boundary_blocks_colleague_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cur = _FakeCursor(fetchone=(COLLEAGUE,))
    _patch_pool(monkeypatch, computer_cli_guard, _FakeConn(cur))

    with pytest.raises(HTTPException) as exc:
        await computer_cli_guard.enforce_computer_token_boundary(OWNER, workspace_id=WS_FOREIGN_ID)
    assert exc.value.status_code == 404


def test_computer_token_automation_sql_covers_pinned_and_saved_from_threads() -> None:
    sql = computer_cli_guard.computer_token_automation_sql("a", "%s")
    assert "a.conversation_thread_id" in sql
    assert "a.metadata->>'saved_from_thread_id'" in sql
    assert _count_positional(sql) == 3


@pytest.mark.asyncio
async def test_automation_detail_history_and_last_execution_filtered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Detail: get_automation with computer_id filters row + last_execution.
    cur = _FakeCursor(fetchone=None)
    _patch_pool(monkeypatch, automation_db, _FakeConn(cur))
    row = await automation_db.get_automation(AUTO_ID, OWNER, computer_id=COMP_ID)
    assert row is None
    detail_sql, detail_params = cur.executed[0]
    assert "conversation_thread_id" in detail_sql
    assert "saved_from_thread_id" in detail_sql
    assert "has_personal_integration_data" in detail_sql
    assert _count_positional(detail_sql) == len(detail_params)

    # Unscoped list with for_computer_token=True and computer_id=None filters last_execution.
    cur = _FakeCursor(fetchone={"cnt": 0}, fetchall=[])
    _patch_pool(monkeypatch, automation_db, _FakeConn(cur))
    await automation_db.list_automations(OWNER, for_computer_token=True, limit=10, offset=0)
    _, _ = cur.executed[0]
    list_sql, list_params = cur.executed[1]
    assert "et_ct.conversation_thread_id = u.conversation_thread_id" in list_sql
    assert "et_ct.conversation_thread_id = c.conversation_thread_id" in list_sql
    assert "et_ct.conversation_thread_id = n.conversation_thread_id" in list_sql
    assert _count_positional(list_sql) == len(list_params)

    # History: 404 when automation_visible_to_computer returns False.
    monkeypatch.setattr(
        company_auto_db,
        "get_automation_history_row",
        create_autospec(
            company_auto_db.get_automation_history_row,
            return_value={"automation_id": AUTO_ID, "user_id": OWNER, "scope": "personal", "audit_history": []},
        ),
    )
    monkeypatch.setattr(
        computer_cli_guard,
        "automation_visible_to_computer",
        create_autospec(computer_cli_guard.automation_visible_to_computer, return_value=False),
    )
    principal = Principal(user_id=OWNER, auth="computer", computer_id=COMP_ID)
    with pytest.raises(HTTPException) as exc:
        await company_auto_svc.get_automation_modification_history(principal, AUTO_ID)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_five_list_queries_filter_before_pagination_and_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1a. get_workspace_threads
    cur = _FakeCursor(fetchone={"total": 0}, fetchall=[])
    _patch_pool(monkeypatch, threads_read, _FakeConn(cur))
    await threads_read.get_workspace_threads(
        WS_ID, viewer_user_id=OWNER, for_computer_token=True, limit=10, offset=5
    )
    count_sql, count_params = cur.executed[0]
    page_sql, page_params = cur.executed[1]
    assert "has_personal_integration_data" in count_sql
    assert page_sql.index("has_personal_integration_data") < page_sql.index("LIMIT %s OFFSET %s")
    assert _count_positional(count_sql) == len(count_params)
    assert _count_positional(page_sql) == len(page_params)

    # 1b. get_threads_for_user
    cur = _FakeCursor(fetchone={"total": 0}, fetchall=[])
    _patch_pool(monkeypatch, threads_read, _FakeConn(cur))
    await threads_read.get_threads_for_user(OWNER, for_computer_token=True, limit=10, offset=5)
    count_sql, count_params = cur.executed[0]
    page_sql, page_params = cur.executed[1]
    assert "has_personal_integration_data" in count_sql
    assert "w.user_id = %s" in count_sql
    assert page_sql.index("has_personal_integration_data") < page_sql.index("LIMIT %s OFFSET %s")
    assert _count_positional(count_sql) == len(count_params)
    assert _count_positional(page_sql) == len(page_params)

    # 2. get_side_chats
    cur = _FakeCursor(fetchall=[])
    _patch_pool(monkeypatch, threads_read, _FakeConn(cur))
    await threads_read.get_side_chats(THREAD_ID, WS_ID, OWNER, for_computer_token=True)
    sc_sql, sc_params = cur.executed[0]
    assert "JOIN workspaces w" in sc_sql
    assert "has_personal_integration_data" in sc_sql
    assert _count_positional(sc_sql) == len(sc_params)

    # 3. read_reached_bots & read_reached_page
    cur = _FakeCursor(fetchall=[])
    _patch_pool(monkeypatch, agent_messages_db, _FakeConn(cur))
    await agent_messages_db.read_reached_bots(
        OWNER, sender_thread_id=THREAD_ID, workspace_id=None, for_computer_token=True
    )
    await agent_messages_db.read_reached_page(
        OWNER, sender_thread_id=THREAD_ID, started_by=None, workspace_id=None,
        limit=10, offset=0, for_computer_token=True,
    )
    bots_sql, _ = cur.executed[0]
    page_sql, _ = cur.executed[1]
    assert "has_personal_integration_data" in bots_sql
    assert page_sql.index("has_personal_integration_data") < page_sql.index("LIMIT %(limit)s")

    # 4. list_automations
    cur = _FakeCursor(fetchone={"cnt": 0}, fetchall=[])
    _patch_pool(monkeypatch, automation_db, _FakeConn(cur))
    await automation_db.list_automations(OWNER, for_computer_token=True, limit=10, offset=0)
    auto_cnt_sql, auto_cnt_params = cur.executed[0]
    auto_page_sql, auto_page_params = cur.executed[1]
    assert "saved_from_thread_id" in auto_cnt_sql
    assert "conversation_thread_id" in auto_cnt_sql
    assert "has_personal_integration_data" in auto_cnt_sql
    assert _count_positional(auto_cnt_sql) == len(auto_cnt_params)
    assert _count_positional(auto_page_sql) == len(auto_page_params)

    # 5. list_executions (both branches)
    cur = _FakeCursor(fetchall=[])
    _patch_pool(monkeypatch, automation_exec_db, _FakeConn(cur))
    await automation_exec_db.list_executions(
        OWNER, for_computer_token=True, limit=10, offset=0
    )
    ex_sql, ex_params = cur.executed[0]
    assert "has_personal_integration_data" in ex_sql
    assert ex_sql.index("has_personal_integration_data") < ex_sql.index("LIMIT %s OFFSET %s")
    assert _count_positional(ex_sql) == len(ex_params)

    cur = _FakeCursor(fetchall=[])
    _patch_pool(monkeypatch, automation_exec_db, _FakeConn(cur))
    await automation_exec_db.list_executions(
        OWNER, computer_id=COMP_ID, for_computer_token=True, limit=10, offset=0
    )
    ex2_sql, ex2_params = cur.executed[0]
    assert "has_personal_integration_data" in ex2_sql
    assert "saved_from_thread_id" in ex2_sql
    assert _count_positional(ex2_sql) == len(ex2_params)


# -- Item 6 (R1) + Item 3 (R2): §4.2 dispatch guards & automation targets ----


@pytest.mark.asyncio
async def test_dispatch_guards_block_outbound_personal_and_channel_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    principal = Principal(user_id=OWNER, auth="computer", computer_id=COMP_ID)
    call = CliCall(principal=principal, call_id="call-1", thread_id=THREAD_ID, run_id=RUN_ID)
    req = _make_request(principal=principal, call=call)

    orig_outbound = colleague_outbound_guard.is_run_outbound_blocked
    orig_personal = pi_guard.check_personal_thread_dispatch_allowed
    orig_boundary = computer_cli_guard.enforce_computer_token_boundary

    # Outbound blocked
    monkeypatch.setattr(
        computer_cli_guard,
        "is_run_outbound_blocked",
        create_autospec(orig_outbound, return_value=True),
    )
    with pytest.raises(HTTPException) as exc1:
        await computer_cli_guard.enforce_computer_dispatch_guards(req, principal)
    assert exc1.value.status_code == 403
    assert exc1.value.detail["type"] == "colleague_outbound_blocked"

    # Personal thread dispatch
    monkeypatch.setattr(
        computer_cli_guard,
        "is_run_outbound_blocked",
        create_autospec(orig_outbound, return_value=False),
    )
    monkeypatch.setattr(
        computer_cli_guard,
        "check_personal_thread_dispatch_allowed",
        create_autospec(orig_personal, return_value=(False, "private thread")),
    )
    with pytest.raises(HTTPException) as exc2:
        await computer_cli_guard.enforce_computer_dispatch_guards(req, principal)
    assert exc2.value.status_code == 403
    assert exc2.value.detail["type"] == "personal_thread_dispatch_forbidden"

    # Channel-bound target thread
    monkeypatch.setattr(
        computer_cli_guard,
        "check_personal_thread_dispatch_allowed",
        create_autospec(orig_personal, return_value=(True, None)),
    )
    monkeypatch.setattr(
        computer_cli_guard,
        "enforce_computer_token_boundary",
        create_autospec(orig_boundary),
    )
    monkeypatch.setattr(
        stop_notice_guard,
        "is_channel_bound",
        create_autospec(stop_notice_guard.is_channel_bound, return_value=True),
    )
    with pytest.raises(HTTPException) as exc3:
        await computer_cli_guard.enforce_computer_dispatch_guards(
            req, principal, target_thread_id=TARGET_THREAD_ID, check_channel_bound=True
        )
    assert exc3.value.status_code == 403
    assert exc3.value.detail["type"] == "channel_bound"


@pytest.mark.asyncio
async def test_dispatch_guards_check_body_and_stored_automation_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    principal = Principal(user_id=OWNER, auth="computer", computer_id=COMP_ID)
    req = _make_request(principal=principal)
    orig_boundary = computer_cli_guard.enforce_computer_token_boundary

    # Stored automation pinned to a private thread is rejected with 404.
    cur = _FakeCursor(fetchone=(WS_ID, PRIVATE_THREAD_ID, None))
    _patch_pool(monkeypatch, computer_cli_guard, _FakeConn(cur))
    boundary_spy = create_autospec(
        orig_boundary,
        side_effect=lambda _uid, *, workspace_id=None, thread_id=None: (
            (_ for _ in ()).throw(HTTPException(status_code=404, detail="Thread not found"))
            if thread_id == PRIVATE_THREAD_ID
            else None
        ),
    )
    monkeypatch.setattr(computer_cli_guard, "enforce_computer_token_boundary", boundary_spy)

    with pytest.raises(HTTPException) as exc:
        await computer_cli_guard.enforce_computer_dispatch_guards(
            req,
            principal,
            automation_id=AUTO_ID,
            target_workspace_id=WS_ID,
        )
    assert exc.value.status_code == 404
    called_targets = [
        (c.kwargs.get("workspace_id"), c.kwargs.get("thread_id"))
        for c in boundary_spy.await_args_list
    ]
    assert (WS_ID, None) in called_targets
    assert (WS_ID, PRIVATE_THREAD_ID) in called_targets


# -- Item 7 (R1): Owner 401 Chinese pause/recovery hint ----------------------


@pytest.mark.asyncio
async def test_computer_token_refused_detail_returns_chinese_hint_only_when_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tok = f"lac1.{COMP_ID}.secret"

    monkeypatch.setenv("DALTON_CAP_COMPUTER_CLI", "false")
    assert (
        await computer_cli_guard.computer_token_refused_detail(tok)
        == computer_cli_guard.DEFAULT_INVALID_COMPUTER_TOKEN_MESSAGE
    )

    monkeypatch.setenv("DALTON_CAP_COMPUTER_CLI", "true")
    monkeypatch.setattr(
        computer_db,
        "get_computer",
        create_autospec(computer_db.get_computer, return_value={"user_id": OWNER}),
    )
    check_stub = create_autospec(
        colleague_outbound_guard.computer_has_active_cross_user_run,
        return_value=True,
    )
    monkeypatch.setattr(computer_cli_guard, "computer_has_active_cross_user_run", check_stub)
    msg = await computer_cli_guard.computer_token_refused_detail(tok)
    assert msg == computer_cli_guard.COLLEAGUE_ACTIVE_TOKEN_PAUSED_MESSAGE
    assert check_stub.call_args.kwargs["fail_closed"] is False

    monkeypatch.setattr(
        computer_cli_guard,
        "computer_has_active_cross_user_run",
        create_autospec(
            colleague_outbound_guard.computer_has_active_cross_user_run,
            return_value=False,
        ),
    )
    assert (
        await computer_cli_guard.computer_token_refused_detail(tok)
        == computer_cli_guard.DEFAULT_INVALID_COMPUTER_TOKEN_MESSAGE
    )


@pytest.mark.parametrize(("computer_id", "kept"), [(None, True), ("c-1", False)])
def test_write_reply_carries_last_run_for_a_session_only(computer_id, kept) -> None:
    principal = Principal("u1", "computer" if computer_id else "session", computer_id=computer_id)
    reply = SimpleNamespace(last_execution={"conversation_thread_id": "t1"})
    assert computer_cli_guard.write_response_for(principal, reply) is reply
    assert (reply.last_execution is not None) is kept


# -- Step 2: is_turn_cli_available, requires_turn_cli, system user keep() ----


def test_is_turn_cli_available_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID

    monkeypatch.setenv("DALTON_CAP_COMPUTER_CLI", "false")
    assert (
        computer_cli_guard.is_turn_cli_available(
            user_id=OWNER, workspace_owner_id=OWNER, is_shared=False
        )
        is False
    )

    monkeypatch.setenv("DALTON_CAP_COMPUTER_CLI", "true")
    assert (
        computer_cli_guard.is_turn_cli_available(
            user_id=OWNER, workspace_owner_id=OWNER, is_shared=False
        )
        is True
    )
    assert (
        computer_cli_guard.is_turn_cli_available(
            user_id=COLLEAGUE, workspace_owner_id=OWNER, is_shared=False
        )
        is False
    )
    assert (
        computer_cli_guard.is_turn_cli_available(
            user_id=OWNER, workspace_owner_id=OWNER, is_shared=True
        )
        is False
    )
    assert (
        computer_cli_guard.is_turn_cli_available(
            user_id=COMPANY_SYSTEM_USER_ID,
            workspace_owner_id=COMPANY_SYSTEM_USER_ID,
            is_shared=False,
        )
        is False
    )


def test_requires_turn_cli_applies_at_deployment_and_turn_levels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness.agent.middleware.skills import dalton_registry
    from harness.agent.middleware.skills.registry import (
        get_skill_registry,
        list_skills,
        turn_skill_registry,
    )
    from harness.agent.subagents.ceiling import ToolCeiling
    from src.server.handlers.chat.request_prep import turn_skill_names
    from src.server.services.agent_profiles import TurnScope

    gated = dalton_registry.turn_cli_gated_skills()
    assert {"langalpha-doc", "chart-layout", "knowledge-base", "org-catalog", "org-admin"} <= gated

    # Deployment level: off -> hidden everywhere.
    monkeypatch.setenv("DALTON_CAP_COMPUTER_CLI", "false")
    assert not (gated & set(get_skill_registry()))
    assert not (gated & {s["name"] for s in list_skills()})

    # Turn level: on -> visible when config.turn_cli_available=True, withheld when False.
    monkeypatch.setenv("DALTON_CAP_COMPUTER_CLI", "true")
    assert "langalpha-doc" in get_skill_registry()
    ceiling = ToolCeiling()
    allowed_cfg = SimpleNamespace(
        withheld_skills=frozenset(),
        skill_servers=None,
        feature_enabled=lambda _name: True,
        disabled_skills=(),
        user_skills=(),
        user_skill_dir=None,
        workspace_skill_dir=None,
        turn_cli_available=True,
    )
    blocked_cfg = SimpleNamespace(**{**allowed_cfg.__dict__, "turn_cli_available": False})
    allowed_reg, _ = turn_skill_registry(allowed_cfg, ceiling, reach=None, connected=None)
    blocked_reg, blocked_withheld = turn_skill_registry(
        blocked_cfg, ceiling, reach=None, connected=None
    )
    assert "langalpha-doc" in allowed_reg
    assert not (gated & set(blocked_reg))
    assert gated <= blocked_withheld

    scope = TurnScope(ceiling=ceiling)
    allowed_names = turn_skill_names(allowed_cfg, scope)
    blocked_names = turn_skill_names(blocked_cfg, scope)
    assert allowed_names is not None and "langalpha-doc" in allowed_names
    assert blocked_names is not None and not (gated & blocked_names)


@pytest.mark.asyncio
async def test_keep_refuses_company_system_user_even_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID

    monkeypatch.setenv("DALTON_CAP_COMPUTER_CLI", "true")
    db_stub = create_autospec(cli_tokens_db)
    monkeypatch.setattr(cli_tokens, "db", db_stub)
    write_spy = create_autospec(_write_token_spec, return_value=True)

    assert (
        await cli_tokens.keep(COMP_ID, COMPANY_SYSTEM_USER_ID, "sbx-1", "docker", write_spy)
        is False
    )
    db_stub.current.assert_not_awaited()
    write_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_should_quote_side_chat_attachment_for_cross_user_and_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.thread_handles import should_quote_side_chat_attachment
    from src.server.database.conversation import threads_read

    meta_mock = create_autospec(
        threads_read.get_thread_auth_meta,
        return_value=thread_row(**{"has_personal_integration_data": False}),
    )
    monkeypatch.setattr(threads_read, "get_thread_auth_meta", meta_mock)

    monkeypatch.setenv("DALTON_CAP_COMPUTER_CLI", "true")
    assert (
        await should_quote_side_chat_attachment(
            "t-1", is_shared_access=False, reader_id=OWNER, workspace_owner_id=OWNER
        )
        is False
    )
    assert (
        await should_quote_side_chat_attachment(
            "t-1", is_shared_access=True, reader_id=OWNER, workspace_owner_id=OWNER
        )
        is True
    )
    assert (
        await should_quote_side_chat_attachment(
            "t-1", is_shared_access=False, reader_id=COLLEAGUE, workspace_owner_id=OWNER
        )
        is True
    )

    meta_mock.return_value = {"has_personal_integration_data": True}
    assert (
        await should_quote_side_chat_attachment(
            "t-1", is_shared_access=False, reader_id=OWNER, workspace_owner_id=OWNER
        )
        is True
    )

    meta_mock.return_value = {"has_personal_integration_data": False}
    monkeypatch.setenv("DALTON_CAP_COMPUTER_CLI", "false")
    assert (
        await should_quote_side_chat_attachment(
            "t-1", is_shared_access=False, reader_id=OWNER, workspace_owner_id=OWNER
        )
        is True
    )


@pytest.mark.asyncio
async def test_list_automations_computer_scope_pagination_param_order(monkeypatch):
    """Sync #44 regression: paged subquery binds (*params, limit, offset) before lateral reach_params."""
    from src.server.database import automation as automation_db

    home_id = "00000000-0000-0000-0000-000000000001"
    comp_id = "11111111-1111-1111-1111-111111111111"
    executed: list[tuple[str, tuple]] = []

    class _Cur:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def execute(self, sql, params):
            executed.append((sql, tuple(params)))

        async def fetchone(self):
            return {"cnt": 0}

        async def fetchall(self):
            return []

    class _Conn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        def cursor(self, **_kw):
            return _Cur()

    monkeypatch.setattr(automation_db, "get_db_connection", lambda: _Conn())
    monkeypatch.setattr(automation_db, "get_home_workspace_id", lambda _u: home_id)

    rows, total = await automation_db.list_automations(
        OWNER,
        status="active",
        computer_id=comp_id,
        for_computer_token=True,
        limit=10,
        offset=5,
    )

    assert rows == []
    assert total == 0
    assert len(executed) == 2
    page_sql, page_params = executed[1]
    assert "LIMIT %s OFFSET %s" in page_sql
    assert page_sql.count("%s") == len(page_params)
    expected_where = (OWNER, "active", home_id, comp_id, OWNER, OWNER, OWNER)
    expected_reach = (home_id, comp_id) * 6
    assert page_params == (*expected_where, 10, 5, *expected_reach)
    assert page_sql.index("LIMIT %s OFFSET %s") < page_sql.index("LEFT JOIN LATERAL")

