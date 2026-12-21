"""Step 2 regression tests for ``src.dalton.sharing_hooks`` (messages, turn admission, fork, lock_run_workspace)."""

from __future__ import annotations

from typing import Any
from unittest.mock import create_autospec

import psycopg
import pytest
from fastapi import HTTPException

from src.config import settings as app_settings
from src.dalton import sharing as dalton_sharing
from src.dalton import sharing_hooks
from src.server.app.threads import messaging
from src.server.services.shared_workspaces.access import Access


def _set_profile_mode(
    monkeypatch: pytest.MonkeyPatch,
    *,
    profile: str = "core",
    auth_mode: str = "local",
    colleague_sharing: bool = False,
    dispatch: bool = False,
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_PROFILE", profile)
    monkeypatch.setenv("APP_ENV", "" if profile == "everflow" else profile)
    monkeypatch.setenv("DALTON_AUTH_MODE", auth_mode)
    monkeypatch.setenv("DALTON_CAP_COLLEAGUE_SHARING", "1" if colleague_sharing else "0")
    monkeypatch.setenv("DALTON_COLLEAGUE_DISPATCH_ENABLED", "1" if dispatch else "0")


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["supabase", "local"])
async def test_foreign_thread_write_external_member_gets_404_when_sharing_off(
    monkeypatch: pytest.MonkeyPatch,
    auth_mode: str,
) -> None:
    _set_profile_mode(
        monkeypatch, profile="core", auth_mode=auth_mode, colleague_sharing=False, dispatch=False
    )
    thread_meta = {
        "user_id": "owner-b",
        "thread_user_id": "owner-b",
        "workspace_owner_id": "owner-b",
        "workspace_id": "ws-b",
        "is_shareable_thread": True,
        "has_personal_integration_data": False,
    }
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, return_value="external"),
    )
    monkeypatch.setattr(
        dalton_sharing.conv_db,
        "get_thread_auth_meta",
        create_autospec(dalton_sharing.conv_db.get_thread_auth_meta, return_value=thread_meta),
    )

    with pytest.raises(HTTPException) as exc:
        await messaging._authorize_foreign_thread_write("th-b", "ext-u", thread_meta)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["supabase", "local"])
async def test_foreign_thread_write_personal_private_gets_404_when_sharing_off(
    monkeypatch: pytest.MonkeyPatch,
    auth_mode: str,
) -> None:
    _set_profile_mode(
        monkeypatch, profile="core", auth_mode=auth_mode, colleague_sharing=False, dispatch=False
    )
    thread_meta = {
        "user_id": "owner-b",
        "thread_user_id": "owner-b",
        "workspace_owner_id": "owner-b",
        "workspace_id": "ws-b",
        "is_shareable_thread": False,
        "has_personal_integration_data": True,
    }
    monkeypatch.setattr(
        dalton_sharing.conv_db,
        "get_thread_auth_meta",
        create_autospec(dalton_sharing.conv_db.get_thread_auth_meta, return_value=thread_meta),
    )

    with pytest.raises(HTTPException) as exc:
        await messaging._authorize_foreign_thread_write("th-priv", "int-a", thread_meta)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("dispatch", [False, True])
async def test_foreign_thread_write_local_sharing_on_single_call_by_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    dispatch: bool,
) -> None:
    _set_profile_mode(
        monkeypatch, profile="core", auth_mode="local", colleague_sharing=True, dispatch=dispatch
    )
    thread_meta = {
        "user_id": "owner-b",
        "thread_user_id": "owner-b",
        "workspace_owner_id": "owner-b",
        "workspace_id": "ws-b",
    }
    req_stub = create_autospec(dalton_sharing.require_thread_access, return_value="owner-b")
    monkeypatch.setattr(dalton_sharing, "require_thread_access", req_stub)

    if dispatch:
        access = await messaging._authorize_foreign_thread_write("th-b", "int-a", thread_meta)
        assert isinstance(access, Access)
        assert access.owner_id == "owner-b"
        req_stub.assert_awaited_once()
        assert req_stub.await_args.kwargs["need"] == "write"
    else:
        with pytest.raises(HTTPException) as exc:
            await messaging._authorize_foreign_thread_write("th-b", "int-a", thread_meta)
        assert exc.value.status_code == 403
        req_stub.assert_awaited_once()
        assert req_stub.await_args.kwargs["need"] == "read"


@pytest.mark.asyncio
@pytest.mark.parametrize("dispatch", [False, True])
async def test_colleague_turn_workspace_local_sharing_on_dispatch_modes(
    monkeypatch: pytest.MonkeyPatch,
    dispatch: bool,
) -> None:
    _set_profile_mode(
        monkeypatch, profile="core", auth_mode="local", colleague_sharing=True, dispatch=dispatch
    )
    ws = {"workspace_id": "ws-b", "user_id": "owner-b", "config": {}}
    req_ws_stub = create_autospec(dalton_sharing.require_workspace_access, return_value=ws)
    monkeypatch.setattr(dalton_sharing, "require_workspace_access", req_ws_stub)

    if dispatch:
        await sharing_hooks.authorize_colleague_turn_workspace(ws, "int-a", channel="web")
        req_ws_stub.assert_awaited_once()
        assert req_ws_stub.await_args.kwargs["need"] == "write"
    else:
        with pytest.raises(HTTPException) as exc:
            await sharing_hooks.authorize_colleague_turn_workspace(ws, "int-a", channel="web")
        assert exc.value.status_code == 403
        req_ws_stub.assert_awaited_once()
        assert req_ws_stub.await_args.kwargs["need"] == "read"


@pytest.mark.asyncio
async def test_colleague_turn_workspace_revoked_maps_existing_thread_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_profile_mode(
        monkeypatch, profile="core", auth_mode="local", colleague_sharing=True, dispatch=True
    )
    ws = {"workspace_id": "ws-b", "user_id": "owner-b", "config": {}}
    monkeypatch.setattr(
        dalton_sharing,
        "require_workspace_access",
        create_autospec(
            dalton_sharing.require_workspace_access,
            side_effect=HTTPException(status_code=404, detail="Workspace not found"),
        ),
    )

    with pytest.raises(dalton_sharing.ColleagueAccessRevokedError):
        await sharing_hooks.authorize_colleague_turn_workspace(
            ws, "int-a", channel="web", is_existing_colleague_thread=True
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["supabase", "local"])
async def test_verify_locked_colleague_access_blocks_and_allows_tail_turn_when_sharing_off(
    monkeypatch: pytest.MonkeyPatch,
    auth_mode: str,
) -> None:
    _set_profile_mode(
        monkeypatch, profile="core", auth_mode=auth_mode, colleague_sharing=False, dispatch=False
    )
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    ws: dict[str, Any] = {
        "workspace_id": "ws-b",
        "user_id": "owner-b",
        "thread_user_id": "caller-a",
        "thread_metadata": {},
        "config": {},
    }
    common_kwargs: dict[str, Any] = {
        "conn": conn,
        "workspace": ws,
        "thread_id": "th-cross",
        "turn_user_id": "caller-a",
        "is_tail_turn": False,
        "retry_of_run_id": None,
        "request": None,
        "wakeup_notice_ids": None,
        "is_internal": False,
        "is_dispatch": False,
        "is_internal_dispatch": False,
        "query_type": None,
        "report_source": None,
        "report_source_kind": None,
        "report_source_id": None,
        "origin_channel": "web",
    }

    orig_rwa = dalton_sharing.require_workspace_access
    orig_vstt = dalton_sharing.verify_server_tail_turn

    # Ordinary new turn must fail closed even after sharing is disabled.
    monkeypatch.setattr(
        dalton_sharing,
        "require_workspace_access",
        create_autospec(
            orig_rwa,
            side_effect=HTTPException(status_code=403, detail="Forbidden"),
        ),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "verify_server_tail_turn",
        create_autospec(orig_vstt, return_value=False),
    )
    meta_new: dict[str, Any] = {}
    with pytest.raises(dalton_sharing.ColleagueAccessRevokedError):
        await sharing_hooks.verify_locked_colleague_access(
            run_metadata=meta_new, **common_kwargs
        )
    assert "tail_turn_no_new_work" not in meta_new

    # Ledger-verified tail turn returns True and marks tail_turn_no_new_work.
    monkeypatch.setattr(
        dalton_sharing,
        "verify_server_tail_turn",
        create_autospec(orig_vstt, return_value=True),
    )
    meta_tail: dict[str, Any] = {}
    result = await sharing_hooks.verify_locked_colleague_access(
        run_metadata=meta_tail, **common_kwargs
    )
    assert result is True
    assert meta_tail["tail_turn_no_new_work"] is True

    # Same-owner fast path skips require_workspace_access completely.
    rwa_stub = create_autospec(orig_rwa, return_value=ws)
    monkeypatch.setattr(dalton_sharing, "require_workspace_access", rwa_stub)
    same_owner_kwargs = {**common_kwargs, "turn_user_id": "owner-b"}
    assert (
        await sharing_hooks.verify_locked_colleague_access(
            run_metadata={}, **same_owner_kwargs
        )
        is False
    )
    rwa_stub.assert_not_awaited()


@pytest.mark.asyncio
async def test_external_member_404_via_real_routes_when_sharing_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real /messages, /retry, and /steers/{key}/send-now routes return 404 to external
    members on foreign threads when colleague sharing is off, with zero writes entered."""
    from src.server.dependencies.principal import Principal
    from src.server.dependencies.usage_limits import ChatAuthResult, chat_limit_for
    from src.server.models.chat import ChatRequest
    from src.server.database.runs import lifecycle as runs_lifecycle
    from src.server.services.runs import admission as runs_admission

    _set_profile_mode(
        monkeypatch, profile="core", auth_mode="local", colleague_sharing=False, dispatch=False
    )
    thread_id = "11111111-1111-4111-8111-111111111111"
    foreign_meta = {
        "user_id": "owner-b",
        "thread_user_id": "owner-b",
        "workspace_owner_id": "owner-b",
        "workspace_id": "22222222-2222-4222-8222-222222222222",
        "is_shareable_thread": True,
        "has_personal_integration_data": False,
    }
    monkeypatch.setattr(
        messaging,
        "get_thread_auth_meta",
        create_autospec(messaging.get_thread_auth_meta, return_value=foreign_meta),
    )
    monkeypatch.setattr(
        dalton_sharing.conv_db,
        "get_thread_auth_meta",
        create_autospec(dalton_sharing.conv_db.get_thread_auth_meta, return_value=foreign_meta),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, return_value="external"),
    )
    monkeypatch.setattr(
        messaging,
        "is_server_request",
        create_autospec(messaging.is_server_request, return_value=False),
    )
    monkeypatch.setattr(
        messaging,
        "_get_service_token",
        create_autospec(messaging._get_service_token, return_value=""),
    )
    import src.dalton.maintenance_gate as maint_gate
    monkeypatch.setattr(
        maint_gate,
        "enforce_maintenance_admission_for_thread",
        create_autospec(maint_gate.enforce_maintenance_admission_for_thread, return_value=None),
    )
    monkeypatch.setattr(
        messaging.cli_approval,
        "admit_retry",
        create_autospec(messaging.cli_approval.admit_retry, return_value=None),
    )

    send_now_stub = create_autospec(runs_admission.send_steer_now, return_value=False)
    monkeypatch.setattr(runs_admission, "send_steer_now", send_now_stub)
    stream_ready_stub = create_autospec(messaging._assert_stream_transport_ready, return_value=None)
    monkeypatch.setattr(messaging, "_assert_stream_transport_ready", stream_ready_stub)
    latest_attempt_stub = create_autospec(runs_lifecycle.get_latest_attempt, return_value=None)
    monkeypatch.setattr(runs_lifecycle, "get_latest_attempt", latest_attempt_stub)

    principal = Principal(user_id="ext-u", auth="session")
    chat_auth = ChatAuthResult(
        user_id="ext-u",
        is_byok=True,
        has_oauth=False,
        access_tier=0,
        burst_slot_id=None,
    )
    raw_req = create_autospec(messaging.Request, instance=True)
    raw_req.headers = {}

    limiter_stub = create_autospec(chat_limit_for, return_value=chat_auth)

    # 1. POST /{thread_id}/messages
    admitted = messaging.AdmittedTurn(
        body=ChatRequest(messages=[{"role": "user", "content": "hi"}]),
        auth=chat_auth,
        thread_id=thread_id,
        principal=principal,
    )
    with pytest.raises(HTTPException) as exc_msg:
        await messaging.send_thread_message(turn=admitted, raw_request=raw_req)
    assert exc_msg.value.status_code == 404

    # 2. POST /{thread_id}/retry
    with pytest.raises(HTTPException) as exc_retry:
        await messaging.retry_thread(
            thread_id=thread_id,
            principal=principal,
            limit=limiter_stub,
            body=None,
            raw_request=raw_req,
        )
    assert exc_retry.value.status_code == 404
    stream_ready_stub.assert_not_awaited()
    latest_attempt_stub.assert_not_awaited()

    # 3. POST /{thread_id}/steers/{request_key}/send-now
    with pytest.raises(HTTPException) as exc_steer:
        await messaging.send_steer_now(
            thread_id=thread_id,
            request_key="rk-1",
            x_user_id="ext-u",
        )
    assert exc_steer.value.status_code == 404
    send_now_stub.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["supabase", "local"])
async def test_lock_run_workspace_real_entrypoint_blocks_and_allows_tail_turn_when_sharing_off(
    monkeypatch: pytest.MonkeyPatch,
    auth_mode: str,
) -> None:
    """Call real ws_db.lock_run_workspace with real require_workspace_access and
    verify_server_tail_turn logic, mocking only lowest DB rows."""
    from src.server.database import workspace as ws_db

    _set_profile_mode(
        monkeypatch, profile="core", auth_mode=auth_mode, colleague_sharing=False, dispatch=False
    )
    ws_id = "22222222-2222-4222-8222-222222222222"
    thread_id = "11111111-1111-4111-8111-111111111111"
    ws_row = {
        "workspace_id": ws_id,
        "user_id": "owner-b",
        "status": "running",
        "name": "B Workspace",
        "thread_user_id": "caller-a",
        "thread_metadata": {},
        "group_chat": False,
        "side_parent": None,
        "config": {},
    }
    ledger_state: dict[str, Any] = {"command_ok": False}

    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    last_sql: list[str] = []

    async def _exec(sql: str, params: Any = None) -> Any:
        last_sql.clear()
        last_sql.append(sql)
        return cur

    async def _fetchone() -> dict[str, Any] | None:
        sql = last_sql[0] if last_sql else ""
        if "FROM command_runs" in sql:
            return {"ok": 1} if ledger_state["command_ok"] else None
        if "FROM workspaces w" in sql:
            return ws_row
        return None

    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = None
    cur.execute.side_effect = _exec
    cur.fetchone.side_effect = _fetchone

    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.cursor.return_value = cur

    monkeypatch.setattr(
        ws_db,
        "workspace_is_moving",
        create_autospec(ws_db.workspace_is_moving, return_value=False),
    )

    # 1. Ordinary new turn rejected (real require_workspace_access fails closed).
    meta_new: dict[str, Any] = {}
    with pytest.raises(dalton_sharing.ColleagueAccessRevokedError):
        await ws_db.lock_run_workspace(
            conn,
            thread_id,
            turn_user_id="caller-a",
            origin_channel="web",
            run_metadata=meta_new,
        )
    assert "tail_turn_no_new_work" not in meta_new

    # 2. Ledger-verified background command report-back admitted as tail turn.
    ledger_state["command_ok"] = True
    meta_tail: dict[str, Any] = {}
    res = await ws_db.lock_run_workspace(
        conn,
        thread_id,
        turn_user_id="caller-a",
        origin_channel="web",
        is_internal_dispatch=True,
        query_type="system",
        report_source={"kind": "command", "command_id": "cmd-1"},
        run_metadata=meta_tail,
    )
    assert res is True
    assert meta_tail["tail_turn_no_new_work"] is True
