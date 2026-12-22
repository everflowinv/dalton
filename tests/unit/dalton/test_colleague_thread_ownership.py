"""Unit tests for colleague thread ownership, soft-delete retention, workspace shell fallback, and CoS tools."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.config import settings as app_settings
from src.dalton import sharing as dalton_sharing
from src.dalton.sharing import (
    build_dispatched_by_meta,
    require_thread_access,
)
from src.server.app import workspaces as workspaces_app
from src.server.dependencies.principal import Principal
from src.server.database import conversation as conv_db
from src.server.database import user as user_db
from src.server.database import workspace as ws_db
from src.server.database.conversation import threads_read as conv_threads_read
from src.server.services.report_back.handoff import executor as handoff_executor
from src.tools.secretary import _commands as sec_commands

USERS_BY_ID: dict[str, dict[str, Any]] = {
    "u-alice": {
        "user_id": "u-alice",
        "email": "alice@dalton.test",
        "name": "Alice Chen",
    },
    "u-bob": {
        "user_id": "u-bob",
        "email": "bob@dalton.test",
        "name": "Bob Wang",
    },
    "u-carol": {
        "user_id": "u-carol",
        "email": "carol@dalton.test",
        "name": "Carol Li",
    },
}

_ORIG_GET_USER = user_db.get_user
_ORIG_GET_USER_TIER = dalton_sharing.get_user_tier
_ORIG_CLASSIFY_OWNER_TIER = dalton_sharing.classify_owner_tier
_ORIG_IS_TEAM_MEMBER = dalton_sharing.is_team_member
_ORIG_GET_USER_COS_SHARING = dalton_sharing.get_user_cos_sharing
_ORIG_GET_WORKSPACE_SHARING = dalton_sharing.get_workspace_sharing


def _setup_internal_team(
    monkeypatch: pytest.MonkeyPatch,
    *,
    dispatch_enabled: bool = True,
    cos_sharing_by_owner: dict[str, bool] | None = None,
    web_sharing_by_ws: dict[str, str] | None = None,
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.setattr(app_settings, "SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv(
        "DALTON_COLLEAGUE_DISPATCH_ENABLED", "true" if dispatch_enabled else "false"
    )

    async def _fake_get_user(uid: str) -> dict[str, Any] | None:
        return USERS_BY_ID.get(uid)

    monkeypatch.setattr(
        user_db, "get_user", create_autospec(_ORIG_GET_USER, side_effect=_fake_get_user)
    )
    async def _fake_get_user_tier(uid: str) -> str:
        return "internal"

    async def _fake_classify_owner_tier(owner_id: str | None) -> str:
        return "internal"

    async def _fake_is_team_member(email: str | None) -> bool:
        return str(email or "").lower() in {
            "alice@dalton.test",
            "bob@dalton.test",
            "carol@dalton.test",
        }

    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(_ORIG_GET_USER_TIER, side_effect=_fake_get_user_tier),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "classify_owner_tier",
        create_autospec(
            _ORIG_CLASSIFY_OWNER_TIER, side_effect=_fake_classify_owner_tier
        ),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "is_team_member",
        create_autospec(_ORIG_IS_TEAM_MEMBER, side_effect=_fake_is_team_member),
    )
    from tests.unit.dalton.conftest import wire_db_roster_doubles

    wire_db_roster_doubles(
        monkeypatch,
        roles_by_id={uid: "internal" for uid in USERS_BY_ID},
        member_emails={"alice@dalton.test", "bob@dalton.test", "carol@dalton.test"},
        holder_user_id="u-alice",
    )

    cos_map = cos_sharing_by_owner or {}

    async def _fake_get_user_cos(
        owner_user_id: str, *, conn: Any | None = None
    ) -> dict[str, Any]:
        return {
            "user_id": owner_user_id,
            "cos_rw_enabled": cos_map.get(owner_user_id, True),
            "updated_at": None,
        }

    monkeypatch.setattr(
        dalton_sharing,
        "get_user_cos_sharing",
        create_autospec(_ORIG_GET_USER_COS_SHARING, side_effect=_fake_get_user_cos),
    )

    web_map = web_sharing_by_ws or {}

    async def _fake_get_ws_sharing(
        workspace_id: str, *, conn: Any | None = None
    ) -> dict[str, Any]:
        val = web_map.get(workspace_id, "rw")
        is_shared = val == "rw"
        level = "rw" if is_shared else "hidden"
        return {
            "workspace_id": workspace_id,
            "shared": is_shared,
            "cos_access": level,
            "web_access": level,
            "updated_by": None,
            "updated_at": None,
        }

    monkeypatch.setattr(
        dalton_sharing,
        "get_workspace_sharing",
        create_autospec(
            _ORIG_GET_WORKSPACE_SHARING, side_effect=_fake_get_ws_sharing
        ),
    )


@pytest.mark.asyncio
async def test_require_thread_access_three_actor_matrix_and_soft_delete_retention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify thread owner A, workspace owner B, and colleague C access matrix + soft-delete retention."""
    _setup_internal_team(
        monkeypatch,
        dispatch_enabled=True,
        web_sharing_by_ws={"ws-bob": "rw"},
    )

    thread_id = str(uuid4())
    ws_state = {"status": "running"}

    async def _fake_get_thread(tid: str, *, conn: Any = None) -> dict[str, Any] | None:
        if tid != thread_id:
            return None
        return {
            "conversation_thread_id": thread_id,
            "workspace_id": "ws-bob",
            "user_id": "u-alice",
            "owner_id": "u-alice",
            "thread_user_id": "u-alice",
            "workspace_owner_id": "u-bob",
            "workspace_status": ws_state["status"],
            "title": "Alice Dispatched Thread",
            "is_shareable_thread": True,
            "metadata": {
                "dispatched_by": {
                    "user_id": "u-alice",
                    "name": "Alice Chen",
                    "channel": "cos",
                }
            },
        }

    async def _fake_get_ws(
        wid: str, *, include_deleted: bool = False
    ) -> dict[str, Any] | None:
        if wid != "ws-bob":
            return None
        if ws_state["status"] == "deleted" and not include_deleted:
            return None
        return {
            "workspace_id": "ws-bob",
            "user_id": "u-bob",
            "name": "Bob Workspace",
            "is_home": False,
            "status": ws_state["status"],
        }

    monkeypatch.setattr(
        conv_db,
        "get_thread_auth_meta",
        create_autospec(conv_db.get_thread_auth_meta, side_effect=_fake_get_thread),
    )
    monkeypatch.setattr(
        ws_db,
        "get_workspace",
        create_autospec(ws_db.get_workspace, side_effect=_fake_get_ws),
    )

    # Actor A (thread owner): can read and write when Bob's workspace has shared=True
    t_read_a = await require_thread_access(thread_id, "u-alice", need="read")
    assert t_read_a == "u-alice"

    t_write_a = await require_thread_access(thread_id, "u-alice", need="write")
    assert t_write_a == "u-alice"

    # Actor B (workspace owner): can read Alice's thread, but CANNOT write/mutate it (step-1 initiator-only rule)
    t_read_b = await require_thread_access(thread_id, "u-bob", need="read")
    assert t_read_b == "u-alice"

    with pytest.raises(HTTPException) as exc_b_write:
        await require_thread_access(thread_id, "u-bob", need="write")
    assert exc_b_write.value.status_code == 403
    assert "工作区所有者仅可查看" in str(exc_b_write.value.detail)

    # Actor C (other colleague): can read when shared=True, cannot write (step-1 initiator-only rule)
    t_read_c = await require_thread_access(thread_id, "u-carol", need="read")
    assert t_read_c == "u-alice"

    with pytest.raises(HTTPException) as exc_c_write:
        await require_thread_access(thread_id, "u-carol", need="write")
    assert exc_c_write.value.status_code == 403

    # Bob flips shared=False -> EVERYONE except owner B gets 404 (no creator fast path, no tail turn).
    _setup_internal_team(
        monkeypatch,
        dispatch_enabled=True,
        web_sharing_by_ws={"ws-bob": "hidden"},
    )
    for actor in ("u-alice", "u-carol"):
        for need in ("read", "write"):
            with pytest.raises(HTTPException) as exc_revoked:
                await require_thread_access(thread_id, actor, need=need)
            assert exc_revoked.value.status_code == 404

    # Owner B can still read Alice's thread inside B's unshared workspace.
    assert await require_thread_access(thread_id, "u-bob", need="read") == "u-alice"

    # Bob soft-deletes workspace -> Alice gets 404 (no retention bypass) and Bob gets 404 on own thread.
    ws_state["status"] = "deleted"
    with pytest.raises(HTTPException) as exc_after_delete:
        await require_thread_access(thread_id, "u-alice", need="read")
    assert exc_after_delete.value.status_code == 404

    bob_own_thread_id = str(uuid4())
    with pytest.raises(HTTPException) as exc_bob_own_deleted:
        await require_thread_access(
            bob_own_thread_id,
            "u-bob",
            need="read",
            owner_id="u-bob",
            workspace_owner_id="u-bob",
            workspace_id="ws-bob",
        )
    assert exc_bob_own_deleted.value.status_code == 404


@pytest.mark.asyncio
async def test_get_workspace_returns_404_when_reverted_to_unshared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When workspace is unshared (shared=False), all non-owners (including thread creators) get 404 (no thread_only shell)."""
    ws_id = str(uuid4())
    _setup_internal_team(
        monkeypatch,
        dispatch_enabled=True,
        web_sharing_by_ws={ws_id: "hidden"},
    )

    now = datetime.now(UTC)
    ws_row = {
        "workspace_id": ws_id,
        "user_id": "u-bob",
        "name": "Bob Workspace",
        "description": "Secret description",
        "dir_name": "Bob_Workspace",
        "previous_dir_names": ["Old_Bob_Workspace"],
        "computer_root_dir": "/home/bob/langalpha",
        "previous_root_dirs": ["/Users/bob/langalpha"],
        "status": "running",
        "is_home": False,
        "config": {},
        "created_at": now,
        "updated_at": now,
    }
    monkeypatch.setattr(
        workspaces_app,
        "db_get_workspace",
        create_autospec(workspaces_app.db_get_workspace, return_value=ws_row),
    )

    for caller in ("u-alice", "u-carol"):
        with pytest.raises(HTTPException) as exc:
            await workspaces_app.get_workspace(ws_row["workspace_id"], x_user_id=caller)
        assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_build_dispatched_by_meta_and_secretary_thread_owner_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """build_dispatched_by_meta populates dispatcher info; verify_thread_owner allows thread owner A to read."""
    _setup_internal_team(monkeypatch)

    meta = await build_dispatched_by_meta("u-alice", "u-bob", channel="cos")
    assert meta == {
        "user_id": "u-alice",
        "name": "Alice Chen",
        "email": "alice@dalton.test",
        "channel": "cos",
    }

    thread_id = str(uuid4())
    thread_row = {
        "conversation_thread_id": thread_id,
        "workspace_id": "ws-bob",
        "user_id": "u-alice",
        "owner_id": "u-alice",
        "thread_user_id": "u-alice",
        "workspace_owner_id": "u-bob",
        "is_shareable_thread": True,
    }
    monkeypatch.setattr(
        conv_threads_read,
        "get_thread_owner_id",
        create_autospec(conv_threads_read.get_thread_owner_id, return_value="u-alice"),
    )
    monkeypatch.setattr(
        conv_threads_read,
        "get_thread_auth_meta",
        create_autospec(conv_threads_read.get_thread_auth_meta, return_value=thread_row),
    )
    monkeypatch.setattr(
        ws_db,
        "get_workspace",
        create_autospec(
            ws_db.get_workspace,
            return_value={
                "workspace_id": "ws-bob",
                "user_id": "u-bob",
                "name": "Bob Workspace",
                "is_home": False,
                "status": "running",
            },
        ),
    )

    # Alice (thread owner) can access and mutate her dispatched thread in Bob's workspace
    err_alice = await sec_commands.verify_thread_owner(
        thread_id, "u-alice", "tc-1", need="write", owner_only=True
    )
    assert err_alice is None

    # Bob (workspace owner, not thread owner) can read Alice's thread on CoS,
    # but is blocked from mutating Alice's thread when owner_only=True or need="write"
    err_bob_read = await sec_commands.verify_thread_owner(
        thread_id, "u-bob", "tc-2", need="read", owner_only=False
    )
    assert err_bob_read is None

    err_bob_mut = await sec_commands.verify_thread_owner(
        thread_id, "u-bob", "tc-3", need="write", owner_only=True
    )
    assert err_bob_mut is not None


@pytest.mark.asyncio
async def test_analyst_report_formats_workspace_owner_attribute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """report_message includes workspace_owner attribute when reporting from a colleague's workspace."""
    monkeypatch.setattr(
        handoff_executor,
        "_workspace_name",
        create_autospec(
            handoff_executor._workspace_name,
            return_value="TSMC Deep Dive",
        ),
    )
    monkeypatch.setattr(
        handoff_executor,
        "_workspace_owner_name",
        create_autospec(
            handoff_executor._workspace_owner_name,
            return_value="Bob Wang",
        ),
    )
    monkeypatch.setattr(
        handoff_executor,
        "_reported_runs",
        create_autospec(handoff_executor._reported_runs, return_value=["run-1"]),
    )
    monkeypatch.setattr(
        handoff_executor,
        "_taken_hand_offs",
        create_autospec(handoff_executor._taken_hand_offs, return_value=[]),
    )
    owed = handoff_executor.OwedAnalystReport(
        origin={"ptc_workspace_id": "ws-bob", "user_id": "u-alice"},
        dispatcher_thread_id="th-cos",
        analyst_thread_id="th-123",
        final_status="completed",
        run_id="run-1",
    )
    msg, report = await handoff_executor.report_message(owed)
    assert report.workspace_name == "TSMC Deep Dive"
    assert report.workspace_owner == "Bob Wang"
    assert 'workspace_owner="Bob Wang"' in msg


@pytest.mark.asyncio
async def test_ensure_thread_writes_dispatched_by_with_workspace_owner_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ensure_thread writes metadata.dispatched_by when workspace_owner_id differs from user_id."""
    from src.server.handlers.chat import request_prep
    from src.server.models.chat import ChatRequest

    _setup_internal_team(monkeypatch)

    monkeypatch.setattr(
        request_prep,
        "_read_prior_thread",
        create_autospec(
            request_prep._read_prior_thread,
            return_value=request_prep.PriorThread(),
        ),
    )
    captured_kwargs: list[dict[str, Any]] = []

    async def _fake_ensure_thread_exists(**kwargs: Any) -> bool:
        captured_kwargs.append(kwargs)
        return False

    monkeypatch.setattr(
        request_prep.qr_db,
        "ensure_thread_exists",
        create_autospec(
            request_prep.qr_db.ensure_thread_exists,
            side_effect=_fake_ensure_thread_exists,
        ),
    )

    req = ChatRequest(messages=[{"role": "user", "content": "Analyze TSMC"}])
    await request_prep.ensure_thread(
        req,
        "th-colleague-1",
        "ws-bob",
        "u-alice",
        initial_query="Analyze TSMC",
        workspace_owner_id="u-bob",
        origin_channel="web",
    )

    assert len(captured_kwargs) == 1
    meta = captured_kwargs[0].get("metadata") or {}
    assert meta.get("dispatched_by") == {
        "user_id": "u-alice",
        "name": "Alice Chen",
        "email": "alice@dalton.test",
        "channel": "web",
    }


@pytest.mark.asyncio
async def test_soft_deleted_workspace_returns_404_for_colleague(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Soft-deleted colleague workspace returns 404 on both workspace detail and thread listing."""
    from src.server.app.threads import crud as threads_crud

    ws_id = str(uuid4())
    _setup_internal_team(monkeypatch, dispatch_enabled=True)

    monkeypatch.setattr(
        workspaces_app,
        "db_get_workspace",
        create_autospec(workspaces_app.db_get_workspace, return_value=None),
    )
    monkeypatch.setattr(
        ws_db,
        "get_workspace",
        create_autospec(ws_db.get_workspace, return_value=None),
    )

    with pytest.raises(HTTPException) as exc_ws:
        await workspaces_app.get_workspace(ws_id, x_user_id="u-alice")
    assert exc_ws.value.status_code == 404

    with pytest.raises(HTTPException) as exc_list:
        await threads_crud.list_threads(
            principal=Principal(user_id="u-alice", auth="session"),
            workspace_id=ws_id,
            limit=20,
            offset=0,
            sort_by="updated_at",
            sort_order="desc",
            platform_prefix=None,
            archived=False,
            group_chats=False,
        )
    assert exc_list.value.status_code == 404


@pytest.mark.asyncio
async def test_get_threads_for_user_excludes_own_deleted_workspaces_and_keeps_colleague_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get_threads_for_user filters out own deleted workspaces (w.user_id = %s AND w.status != 'deleted') while keeping colleague threads (t.user_id = %s AND w.user_id != %s)."""
    from contextlib import asynccontextmanager
    import psycopg

    executed_sql: list[tuple[str, Any]] = []
    cursor = create_autospec(psycopg.AsyncCursor, instance=True)

    async def _fake_execute(sql: str, params: Any = None) -> None:
        executed_sql.append((sql, params))

    async def _fake_fetchone() -> dict[str, Any]:
        return {"total": 0}

    async def _fake_fetchall() -> list[dict[str, Any]]:
        return []

    cursor.execute.side_effect = _fake_execute
    cursor.fetchone.side_effect = _fake_fetchone
    cursor.fetchall.side_effect = _fake_fetchall

    conn = create_autospec(psycopg.AsyncConnection, instance=True)

    @asynccontextmanager
    async def _cursor_cm(*args: Any, **kwargs: Any):
        yield cursor

    conn.cursor.side_effect = _cursor_cm

    @asynccontextmanager
    async def _fake_get_db_connection(existing_conn: Any = None):
        yield existing_conn or conn

    monkeypatch.setattr(
        conv_threads_read.pool,
        "get_db_connection",
        create_autospec(
            conv_threads_read.pool.get_db_connection,
            side_effect=_fake_get_db_connection,
        ),
    )

    threads, total = await conv_threads_read.get_threads_for_user("u-alice")
    assert threads == []
    assert total == 0
    assert len(executed_sql) == 2
    for sql, params in executed_sql:
        assert "w.user_id = %s AND w.status != 'deleted'" in sql
        assert "t.user_id = %s AND w.user_id != %s" in sql
        assert list(params[:3]) == ["u-alice", "u-alice", "u-alice"]

