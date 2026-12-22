"""Unit test matrix for the single-switch colleague sharing rule (design doc §3 & §7)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import create_autospec

import psycopg
import pytest
from fastapi import HTTPException

from src.config import settings as app_settings
from src.dalton import sharing as dalton_sharing
from src.dalton.app import router as dalton_router
from src.dalton.services import personal_integration_guard as pi_guard
from src.server.database import workspace as ws_db
from src.server.database.home_workspace import (
    get_home_stand_in_id,
    get_home_workspace_id,
)
from src.server.services.shared_workspaces import access as sw_access
from src.server.services.shared_workspaces.access import Access, NoAccess


def _enable_sharing(
    monkeypatch: pytest.MonkeyPatch,
    *,
    auth_mode: str = "local",
    cap_enabled: bool = True,
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.setenv("DALTON_AUTH_MODE", auth_mode)
    monkeypatch.setenv("DALTON_CAP_COLLEAGUE_SHARING", "1" if cap_enabled else "0")


_ORIG_TEAM_READER = dalton_sharing.require_team_reader
_ORIG_GET_USER_TIER = dalton_sharing.get_user_tier
_ORIG_CLASSIFY_OWNER = dalton_sharing.classify_owner_tier
_ORIG_GET_SHARING = dalton_sharing.get_workspace_sharing


def _wire_tiers(
    monkeypatch: pytest.MonkeyPatch,
    tiers: dict[str, str],
    *,
    shared_by_ws: dict[str, bool] | None = None,
    inactive_users: set[str] | None = None,
) -> None:
    inactive = inactive_users or set()
    shared_map = shared_by_ws or {}

    async def _team_reader(uid: str | None, *, conn: Any = None) -> str:
        if uid in inactive:
            raise HTTPException(status_code=403, detail="Forbidden")
        return str(uid or "")

    async def _get_user_tier(uid: str, *, conn: Any = None) -> str:
        return tiers.get(uid, "internal")

    async def _classify_owner(owner_id: str | None, *, conn: Any = None) -> str:
        return tiers.get(str(owner_id or ""), "unknown")

    async def _get_sharing(ws_id: str, *, conn: Any = None) -> dict[str, Any]:
        is_shared = bool(shared_map.get(ws_id, False))
        level = "rw" if is_shared else "hidden"
        return {
            "workspace_id": ws_id,
            "shared": is_shared,
            "cos_access": level,
            "web_access": level,
            "updated_by": None,
            "updated_at": None,
        }

    monkeypatch.setattr(
        dalton_sharing,
        "require_team_reader",
        create_autospec(_ORIG_TEAM_READER, side_effect=_team_reader),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(_ORIG_GET_USER_TIER, side_effect=_get_user_tier),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "classify_owner_tier",
        create_autospec(_ORIG_CLASSIFY_OWNER, side_effect=_classify_owner),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_workspace_sharing",
        create_autospec(_ORIG_GET_SHARING, side_effect=_get_sharing),
    )


def _fake_db_cursor(execute_fn: Any):
    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = None
    cur.execute.side_effect = execute_fn

    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.cursor.return_value = cur

    @asynccontextmanager
    async def _tx():
        yield

    conn.transaction.side_effect = _tx

    @asynccontextmanager
    async def _get_conn(existing: Any = None):
        yield existing or conn

    return conn, cur, _get_conn


class TestSingleSwitchAdmissionMatrix:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "caller,owner,shared,is_home,stand_in,former_home,expected",
        [
            # Owner always passes (shared=False, shared=True, Home, former_home, external owner)
            ("u-owner", "u-owner", False, False, False, False, 200),
            ("u-owner", "u-owner", True, False, False, False, 200),
            ("u-owner", "u-owner", False, True, False, False, 200),
            ("u-owner", "u-owner", False, False, False, True, 200),
            ("u-ext", "u-ext", False, False, False, False, 200),
            # Active internal/admin on internal non-Home: shared=True -> 200, shared=False -> 404
            ("u-int", "u-owner", True, False, False, False, 200),
            ("u-admin", "u-owner", True, False, False, False, 200),
            ("u-int", "u-owner", False, False, False, False, 404),
            ("u-admin", "u-owner", False, False, False, False, 404),
            # Inactive internal member -> 403
            ("u-inactive", "u-owner", True, False, False, False, 403),
            # External caller -> ALWAYS 404
            ("u-ext", "u-owner", True, False, False, False, 404),
            ("u-ext", "u-owner", False, False, False, False, 404),
            ("u-ext", "u-owner", False, True, False, False, 404),
            # External-owned workspace -> ALWAYS 404 to everyone else (admins included)
            ("u-int", "u-ext", True, False, False, False, 404),
            ("u-admin", "u-ext", True, False, False, False, 404),
            # Unknown owner tier -> 404
            ("u-int", "u-unknown", True, False, False, False, 404),
            # Home / former_home -> 403 to internal/admin; stand-in -> 404
            ("u-int", "u-owner", True, True, False, False, 403),
            ("u-admin", "u-owner", True, False, False, True, 403),
            ("u-int", "u-owner", True, False, True, False, 404),
            ("u-admin", "u-owner", True, False, True, False, 404),
        ],
    )
    async def test_require_workspace_access_matrix(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caller: str,
        owner: str,
        shared: bool,
        is_home: bool,
        stand_in: bool,
        former_home: bool,
        expected: int,
    ) -> None:
        _enable_sharing(monkeypatch)
        _wire_tiers(
            monkeypatch,
            {
                "u-owner": "internal",
                "u-int": "internal",
                "u-admin": "admin",
                "u-ext": "external",
                "u-inactive": "internal",
                "u-unknown": "unknown",
            },
            shared_by_ws={"ws-target": shared},
            inactive_users={"u-inactive"},
        )
        ws_id = (
            get_home_workspace_id(owner)
            if is_home
            else (get_home_stand_in_id(owner) if stand_in else "ws-target")
        )
        ws = {
            "workspace_id": ws_id,
            "user_id": owner,
            "status": "running",
            "config": {dalton_sharing.FORMER_HOME_KEY: True} if former_home else {},
        }
        if expected == 200:
            res = await dalton_sharing.require_workspace_access(ws, caller, workspace=ws)
            assert res["workspace_id"] == ws_id
        else:
            with pytest.raises(HTTPException) as exc:
                await dalton_sharing.require_workspace_access(ws, caller, workspace=ws)
            assert exc.value.status_code == expected

    @pytest.mark.asyncio
    async def test_thread_access_hook_runs_before_owner_shortcut(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Colleague A opening A's own thread in B's workspace MUST hit the hook before `if owner == caller:`."""
        _enable_sharing(monkeypatch)
        _wire_tiers(
            monkeypatch,
            {"u-a": "internal", "u-b": "internal", "u-c": "internal", "u-ext": "external"},
            shared_by_ws={"ws-b": False},
        )
        meta_a_in_b = {
            "user_id": "u-a",
            "thread_user_id": "u-a",
            "workspace_owner_id": "u-b",
            "workspace_id": "ws-b",
            "workspace_status": "running",
            "workspace_config": {},
            "is_shareable_thread": True,
            "has_personal_integration_data": False,
        }
        orig_get_meta = sw_access.conversation_db.get_thread_auth_meta
        monkeypatch.setattr(
            sw_access.conversation_db,
            "get_thread_auth_meta",
            create_autospec(orig_get_meta, return_value=meta_a_in_b),
        )
        # shared=False -> even thread creator A gets 404 (NoAccess)
        with pytest.raises(NoAccess) as exc_a:
            await sw_access.thread_access("th-1", "u-a")
        assert exc_a.value.status_code == 404

        # Workspace owner B can still read A's thread when shared=False
        acc_b = await sw_access.thread_access("th-1", "u-b")
        assert isinstance(acc_b, Access)
        assert acc_b.owner_id == "u-b"

        # Personal integration private thread -> 404 even for workspace owner B
        private_meta = {
            **meta_a_in_b,
            "is_shareable_thread": False,
            "has_personal_integration_data": True,
        }
        monkeypatch.setattr(
            sw_access.conversation_db,
            "get_thread_auth_meta",
            create_autospec(orig_get_meta, return_value=private_meta),
        )
        with pytest.raises(NoAccess) as exc_b_priv:
            await sw_access.thread_access("th-1", "u-b")
        assert exc_b_priv.value.status_code == 404

        # Flip shared=True -> A, B, and C pass for non-private thread; external still 404
        _wire_tiers(
            monkeypatch,
            {"u-a": "internal", "u-b": "internal", "u-c": "internal", "u-ext": "external"},
            shared_by_ws={"ws-b": True},
        )
        monkeypatch.setattr(
            sw_access.conversation_db,
            "get_thread_auth_meta",
            create_autospec(orig_get_meta, return_value=meta_a_in_b),
        )
        acc_a = await sw_access.thread_access("th-1", "u-a")
        assert acc_a.owner_id == "u-b"
        acc_c = await sw_access.thread_access("th-1", "u-c")
        assert acc_c.owner_id == "u-b"
        with pytest.raises(NoAccess) as exc_ext:
            await sw_access.thread_access("th-1", "u-ext")
        assert exc_ext.value.status_code == 404


class TestSharingStorageAndDualWrite:
    @pytest.mark.asyncio
    async def test_get_workspace_sharing_reads_only_shared_column(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        executed: list[tuple[str, Any]] = []

        async def _exec(sql: str, params: Any = None) -> None:
            executed.append((sql, params))

        conn, cur, get_conn = _fake_db_cursor(_exec)
        cur.fetchone.return_value = {
            "workspace_id": "ws-1",
            "shared": True,
            "updated_by": "u-owner",
            "updated_at": None,
        }
        monkeypatch.setattr(dalton_sharing, "get_db_connection", get_conn)

        res = await dalton_sharing.get_workspace_sharing("ws-1")
        assert res["shared"] is True
        assert res["web_access"] == "rw"
        assert res["cos_access"] == "rw"
        sql = executed[0][0]
        assert "shared" in sql
        assert "cos_access" not in sql
        assert "web_access" not in sql

        # Missing row defaults to shared=False
        cur.fetchone.return_value = None
        missing = await dalton_sharing.get_workspace_sharing("ws-missing")
        assert missing["shared"] is False
        assert missing["web_access"] == "hidden"
        assert missing["cos_access"] == "hidden"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "kwargs,expected_shared,expected_legacy",
        [
            ({"shared": True}, True, "rw"),
            ({"shared": False}, False, "hidden"),
            ({"web_access": "rw"}, True, "rw"),
            ({"web_access": "hidden"}, False, "hidden"),
            ({"web_access": "ro"}, False, "hidden"),
            ({"cos_access": "rw"}, False, "hidden"),
            ({"cos_access": "hidden"}, False, "hidden"),
        ],
    )
    async def test_upsert_workspace_sharing_dual_writes_legacy_columns(
        self,
        monkeypatch: pytest.MonkeyPatch,
        kwargs: dict[str, Any],
        expected_shared: bool,
        expected_legacy: str,
    ) -> None:
        executed: list[tuple[str, Any]] = []

        async def _exec(sql: str, params: Any = None) -> None:
            executed.append((sql, params))

        conn, cur, get_conn = _fake_db_cursor(_exec)
        cur.fetchone.return_value = {
            "workspace_id": "ws-1",
            "shared": expected_shared,
            "updated_by": "u-owner",
            "updated_at": None,
        }
        monkeypatch.setattr(dalton_sharing, "get_db_connection", get_conn)

        res = await dalton_sharing.upsert_workspace_sharing(
            "ws-1", updated_by="u-owner", **kwargs
        )
        assert res["shared"] is expected_shared
        assert res["web_access"] == expected_legacy
        assert res["cos_access"] == expected_legacy
        _, params = executed[0]
        # (ws_id, cos_access, web_access, shared, updated_by)
        assert params == ("ws-1", expected_legacy, expected_legacy, expected_shared, "u-owner")


class TestPersonalGuardAndRouter:
    @pytest.mark.asyncio
    async def test_personal_guard_reads_only_shared_and_treats_external_private(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _enable_sharing(monkeypatch)
        executed: list[str] = []

        async def _exec(sql: str, params: Any = None) -> None:
            executed.append(sql)

        conn, cur, _ = _fake_db_cursor(_exec)
        monkeypatch.setattr(
            "src.dalton.access_tiers.classify_owner_tier",
            create_autospec(dalton_sharing.classify_owner_tier, return_value="internal"),
        )
        # No row -> private=True
        cur.fetchone.side_effect = [None, None]
        assert await pi_guard._is_workspace_effectively_private_tx(
            conn,
            workspace_id="22222222-2222-4222-8222-222222222222",
            ws_owner="u-owner",
            ws_config={},
            caller_user_id="u-owner",
        )
        assert any("SELECT shared" in s for s in executed)
        assert not any("dalton_user_sharing" in s for s in executed)
        assert not any("cos_access" in s or "web_access" in s for s in executed)

        # shared=True -> NOT private
        cur.fetchone.side_effect = [None, {"shared": True}]
        assert not await pi_guard._is_workspace_effectively_private_tx(
            conn,
            workspace_id="22222222-2222-4222-8222-222222222222",
            ws_owner="u-owner",
            ws_config={},
            caller_user_id="u-owner",
        )

        # External owner -> always private=True
        monkeypatch.setattr(
            "src.dalton.access_tiers.classify_owner_tier",
            create_autospec(dalton_sharing.classify_owner_tier, return_value="external"),
        )
        assert await pi_guard._is_workspace_effectively_private_tx(
            conn,
            workspace_id="22222222-2222-4222-8222-222222222222",
            ws_owner="u-ext",
            ws_config={},
            caller_user_id="u-ext",
        )

    @pytest.mark.asyncio
    async def test_external_owner_has_no_sharing_switch_and_admin_gets_404(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _enable_sharing(monkeypatch)
        ws_ext = {
            "workspace_id": "33333333-3333-4333-8333-333333333333",
            "user_id": "u-ext",
            "status": "running",
            "config": {},
        }
        monkeypatch.setattr(
            ws_db, "get_workspace", create_autospec(ws_db.get_workspace, return_value=ws_ext)
        )
        orig_gut = dalton_sharing.get_user_tier
        orig_cot = dalton_sharing.classify_owner_tier
        _wire_tiers(monkeypatch, {"u-ext": "external", "u-admin": "admin"})
        monkeypatch.setattr(
            "src.dalton.access_tiers.is_admin_user",
            create_autospec(
                __import__("src.dalton.access_tiers", fromlist=["is_admin_user"]).is_admin_user,
                side_effect=lambda uid, **_kw: uid == "u-admin",
            ),
        )
        monkeypatch.setattr(
            "src.dalton.access_tiers.get_user_tier",
            create_autospec(orig_gut, side_effect=lambda uid, **_kw: "external" if uid == "u-ext" else "admin"),
        )
        monkeypatch.setattr(
            "src.dalton.access_tiers.classify_owner_tier",
            create_autospec(orig_cot, return_value="external"),
        )

        # External owner sees shared=False, can_edit=False
        resp = await dalton_router.get_workspace_sharing_endpoint(
            ws_ext["workspace_id"], user_id="u-ext"
        )
        assert resp["shared"] is False
        assert resp["can_edit"] is False
        assert resp["owner_external"] is True

        # Admin gets 404 on external-owned workspace
        with pytest.raises(HTTPException) as exc_admin:
            await dalton_router.get_workspace_sharing_endpoint(
                ws_ext["workspace_id"], user_id="u-admin"
            )
        assert exc_admin.value.status_code == 404

        # External owner cannot enable sharing via PUT
        with pytest.raises(HTTPException) as exc_put:
            await dalton_router.update_workspace_sharing_endpoint(
                ws_ext["workspace_id"],
                dalton_router.WorkspaceSharingUpdateRequest(shared=True),
                user_id="u-ext",
            )
        assert exc_put.value.status_code == 403


class TestRound4RevocationAndRestrictions:
    """Round 4: ThreadWatch revoke, list/write revoke, Step-1 mutations, director wrap, sharing-off."""

    @pytest.mark.asyncio
    async def test_thread_watch_ends_stream_on_revoke_and_skips_thread_reach_rule(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from src.server.services.shared_workspaces import access as sw_access
        from src.server.services.shared_workspaces.access import Access, NoAccess, ThreadWatch

        # Owner watching own thread gets no watcher
        assert ThreadWatch.of("th-1", "u-b", Access("u-b", multi_sender=True)) is None

        # Dalton cross-owner admission creates watcher with check_thread_rule=False
        watch = ThreadWatch.of("th-1", "u-a", Access("u-b", multi_sender=True))
        assert watch is not None
        assert watch.check_thread_rule is False

        hidden_called = False

        async def _fail_hidden(*args: Any, **kwargs: Any) -> set[str]:
            nonlocal hidden_called
            hidden_called = True
            return {"th-1"}

        monkeypatch.setattr(
            sw_access.thread_reach,
            "hidden",
            create_autospec(sw_access.thread_reach.hidden, side_effect=_fail_hidden),
        )

        # Past THREAD_RECHECK_S, Dalton watcher must NOT call thread_reach.hidden()
        watch._rule_checked -= sw_access.THREAD_RECHECK_S + 1.0
        assert await watch.ok() is True
        assert hidden_called is False

        # While still admitted, force=True returns True
        orig_ta = sw_access.thread_access
        monkeypatch.setattr(
            sw_access,
            "thread_access",
            create_autospec(orig_ta, return_value=Access("u-b", multi_sender=True)),
        )
        assert await watch.ok(force=True) is True

        # After revoke (NoAccess 404), ok() returns False so stream terminates
        monkeypatch.setattr(
            sw_access,
            "thread_access",
            create_autospec(
                orig_ta,
                side_effect=NoAccess(status_code=404, detail="Thread not found"),
            ),
        )
        assert await watch.ok(force=True) is False

    @pytest.mark.asyncio
    async def test_revoked_thread_absent_from_lists_and_write_or_share_rejected(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from src.dalton import sharing_hooks
        from src.server.database.conversation import threads_read
        from src.server.utils import api as auth_api

        _enable_sharing(monkeypatch)
        _wire_tiers(monkeypatch, {"u-a": "internal", "u-b": "internal"}, shared_by_ws={"ws-b": False})

        # Single SQL predicate is shared across list, labels, lifecycle, attention
        vis_sql, vis_n = sharing_hooks.visible_thread_workspace_sql("w", "%s")
        assert vis_n == 1
        assert "dalton_workspace_sharing" in vis_sql
        assert "dws.shared = TRUE" in vis_sql
        assert "w.status != 'deleted'" in vis_sql

        sql_lc, params_lc = threads_read._lifecycle_snapshot("u-a", 10)
        assert "dws.shared = TRUE" in sql_lc
        assert params_lc == ("u-a", "u-a", 10)

        captured_sqls: list[str] = []

        async def _exec(sql: str, params: Any = None) -> None:
            captured_sqls.append(sql)

        conn, cur, get_conn = _fake_db_cursor(_exec)
        cur.fetchall.return_value = []
        monkeypatch.setattr(threads_read.pool, "get_db_connection", get_conn)
        await threads_read.get_thread_labels(["11111111-1111-4111-8111-111111111111"], "u-a")
        assert any("dws.shared = TRUE" in s and "ws.workspace_id" in s for s in captured_sqls)

        # Rename/archive/delete (authorize_thread_write_or_share) refuses creator after revoke
        meta = {
            "user_id": "u-a",
            "thread_user_id": "u-a",
            "workspace_owner_id": "u-b",
            "workspace_id": "ws-b",
            "workspace_status": "running",
            "workspace_config": {},
            "is_shareable_thread": True,
        }
        monkeypatch.setattr(
            ws_db,
            "get_workspace",
            create_autospec(
                ws_db.get_workspace,
                return_value={"workspace_id": "ws-b", "user_id": "u-b", "status": "running", "config": {}},
            ),
        )
        owner_spy = create_autospec(auth_api.require_thread_owner, return_value="u-a")
        monkeypatch.setattr(auth_api, "require_thread_owner", owner_spy)
        with pytest.raises(HTTPException) as exc:
            await sharing_hooks.authorize_thread_write_or_share(
                "th-1",
                "u-a",
                meta=meta,
                thread_access_fn=create_autospec(sw_access.thread_access),
            )
        assert exc.value.status_code == 404
        owner_spy.assert_not_called()

    @pytest.mark.asyncio
    async def test_colleague_cannot_mutate_thread_while_creator_can(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from src.dalton import sharing_hooks
        from src.server.services.shared_workspaces.access import Access

        _enable_sharing(monkeypatch)
        meta_b_thread = {
            "user_id": "u-b",
            "thread_user_id": "u-b",
            "workspace_owner_id": "u-b",
            "workspace_id": "ws-b",
            "workspace_status": "running",
            "workspace_config": {},
            "is_shareable_thread": True,
        }
        monkeypatch.setattr(
            sharing_hooks.conv_db,
            "get_thread_auth_meta",
            create_autospec(sharing_hooks.conv_db.get_thread_auth_meta, return_value=meta_b_thread),
        )
        ta = create_autospec(sw_access.thread_access, return_value=Access("u-b", multi_sender=True))

        # Colleague u-a cannot mutate u-b's thread (offload / summarize / cancel wakeup / cancel subtask / cancel turn)
        with pytest.raises(HTTPException) as exc:
            await sharing_hooks.authorize_thread_owner_mutation("th-1", "u-a", thread_access_fn=ta)
        assert exc.value.status_code == 403

        # Thread creator u-b CAN mutate own thread
        acc = await sharing_hooks.authorize_thread_owner_mutation("th-1", "u-b", thread_access_fn=ta)
        assert acc.owner_id == "u-b"

    @pytest.mark.asyncio
    async def test_missing_is_shareable_thread_and_deleted_workspace_return_404(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from src.dalton import sharing_hooks
        from src.server.services.shared_workspaces.access import NoAccess

        _enable_sharing(monkeypatch)
        _wire_tiers(monkeypatch, {"u-a": "internal", "u-b": "internal"}, shared_by_ws={"ws-b": True})

        meta_missing_flag = {
            "user_id": "u-b",
            "workspace_owner_id": "u-b",
            "workspace_id": "ws-b",
            "workspace_status": "running",
            "workspace_config": {},
        }
        with pytest.raises(NoAccess) as exc_miss:
            await sharing_hooks.enforce_thread_workspace_access("th-1", meta_missing_flag, "u-a")
        assert exc_miss.value.status_code == 404

        meta_deleted = {
            **meta_missing_flag,
            "workspace_status": "deleted",
            "is_shareable_thread": True,
        }
        with pytest.raises(NoAccess) as exc_del:
            await sharing_hooks.enforce_thread_workspace_access("th-1", meta_deleted, "u-a")
        assert exc_del.value.status_code == 404

    @pytest.mark.asyncio
    async def test_director_knowledge_read_wraps_only_foreign_workspace(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import src.dalton.tools.knowledge_tools as kt_mod
        from src.dalton.database import knowledge as db_knowledge
        from src.dalton.database import verdicts as db_verdicts

        tools = kt_mod.create_knowledge_tools(None)
        read_tool = next(t for t in tools if t.name == "knowledge_read")

        async def _fake_verify(ws_id: str, uid: str, *, owner_only: bool = False) -> dict[str, Any]:
            owner = "u-b" if ws_id == "ws-b" else uid
            return {"workspace_id": ws_id, "user_id": owner}

        monkeypatch.setattr(kt_mod, "verify_workspace_access", _fake_verify)
        monkeypatch.setattr(
            db_knowledge,
            "latest_valid_version",
            create_autospec(db_knowledge.latest_valid_version, return_value={"version_no": 1, "content": {"k": "v"}}),
        )
        monkeypatch.setattr(
            db_knowledge,
            "latest_version",
            create_autospec(db_knowledge.latest_version, return_value={"version_no": 1}),
        )
        monkeypatch.setattr(
            db_verdicts,
            "list_verdicts",
            create_autospec(db_verdicts.list_verdicts, return_value=[]),
        )
        cfg = {"configurable": {"user_id": "u-a", "workspace_id": "ws-a", "agent_role": "chief_of_staff"}}
        own_out = await read_tool.ainvoke({"workspace_id": "ws-a", "doc": "thesis"}, config=cfg)
        assert "<<<EXTERNAL_UNTRUSTED_CONTENT>>>" not in own_out

        foreign_out = await read_tool.ainvoke({"workspace_id": "ws-b", "doc": "thesis"}, config=cfg)
        assert "<<<EXTERNAL_UNTRUSTED_CONTENT>>>" in foreign_out

    @pytest.mark.asyncio
    async def test_wakeup_notice_revoked_and_verify_thread_owner_when_sharing_off(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from src.dalton import settings as ds
        from src.server.database import conversation as conv_db
        from src.tools.secretary import _commands as sec_cmds

        monkeypatch.setattr(dalton_sharing, "_multiuser_auth_enabled", lambda: True)
        monkeypatch.setattr(dalton_sharing, "_sharing_auth_enabled", lambda: False)
        monkeypatch.setattr(ds, "is_dalton_multiuser_auth_enabled", lambda: True)
        monkeypatch.setattr(ds, "is_dalton_sharing_auth_enabled", lambda: False)
        monkeypatch.setattr(
            conv_db,
            "get_thread_by_id",
            create_autospec(conv_db.get_thread_by_id, return_value={"workspace_id": "ws-b", "metadata": {}}),
        )
        monkeypatch.setattr(
            ws_db,
            "get_workspace",
            create_autospec(ws_db.get_workspace, return_value={"workspace_id": "ws-b", "user_id": "u-b", "status": "running", "config": {}}),
        )
        assert (
            await dalton_sharing.is_wakeup_notice_revoked(
                thread_id="th-1", wakeup_id="wk-1", user_id="u-a"
            )
            is True
        )

        # verify_thread_owner also rejects thread creator in colleague workspace when sharing is off
        from src.server.database.conversation import threads_read

        monkeypatch.setattr(
            threads_read,
            "get_thread_owner_id",
            create_autospec(threads_read.get_thread_owner_id, return_value="u-a"),
        )
        monkeypatch.setattr(
            threads_read,
            "get_thread_auth_meta",
            create_autospec(
                threads_read.get_thread_auth_meta,
                return_value={"workspace_id": "ws-b", "workspace_owner_id": "u-b"},
            ),
        )
        cmd = await sec_cmds.verify_thread_owner("th-1", "u-a", "tc-1")
        assert cmd is not None
