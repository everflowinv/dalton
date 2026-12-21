"""Step 1 regression tests for ``src.dalton.sharing_hooks`` and B-class alias cleanup."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import create_autospec

import psycopg
import pytest
from fastapi import HTTPException

from src.config import settings as app_settings
from src.dalton import sharing as dalton_sharing
from src.dalton import sharing_hooks
from src.server.app import share_access, share_links
from src.server.app.threads import crud as threads_crud
from src.server.app.threads import sharing as threads_sharing
from src.server.database.conversation import threads_read
from src.server.database.home_workspace import get_home_stand_in_id
from src.server.services.shared_workspaces.access import Access
from src.server.utils import api as auth_api


async def _async_ta(tid: str, uid: str, meta: dict[str, Any] | None = None) -> Access:
    return Access(uid)


async def _async_wa(w: dict[str, Any] | None, uid: str) -> Access:
    return Access(uid)


async def _async_get_ws(wid: str, include_deleted: bool = False) -> dict[str, Any] | None:
    return None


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


def _autospec_db_pool(executed: list[tuple[str, Any]]):
    cur = create_autospec(psycopg.AsyncCursor, instance=True)

    async def _record_execute(sql: str, params: Any = None) -> Any:
        executed.append((sql, params))
        return cur

    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = None
    cur.execute.side_effect = _record_execute
    cur.fetchone.return_value = {"total": 0}
    cur.fetchall.return_value = []

    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.cursor.return_value = cur

    @asynccontextmanager
    async def _get_conn():
        yield conn

    return create_autospec(threads_read.pool.get_db_connection, side_effect=_get_conn)


def test_b_class_supabase_aliases_removed() -> None:
    assert not hasattr(share_links, "is_dalton_supabase_auth_enabled")
    assert not hasattr(share_access, "is_dalton_supabase_auth_enabled")
    assert not hasattr(threads_sharing, "is_dalton_supabase_auth_enabled")


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["supabase", "local"])
async def test_authorize_thread_read_sharing_off_blocks_existing_cross_user_thread(
    monkeypatch: pytest.MonkeyPatch,
    auth_mode: str,
) -> None:
    _set_profile_mode(monkeypatch, profile="core", auth_mode=auth_mode, colleague_sharing=False)
    meta = {
        "user_id": "caller-a",
        "thread_user_id": "caller-a",
        "workspace_owner_id": "owner-b",
        "workspace_id": "ws-b",
        "is_shareable_thread": True,
        "has_personal_integration_data": False,
    }
    monkeypatch.setattr(
        dalton_sharing.conv_db,
        "get_thread_auth_meta",
        create_autospec(dalton_sharing.conv_db.get_thread_auth_meta, return_value=meta),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, return_value="internal"),
    )
    thread_access_stub = create_autospec(_async_ta, return_value=Access("caller-a"))

    with pytest.raises(HTTPException) as exc:
        await sharing_hooks.authorize_thread_read(
            "th-cross", "caller-a", thread_access_fn=thread_access_stub
        )
    assert exc.value.status_code == 403
    thread_access_stub.assert_not_awaited()


@pytest.mark.asyncio
async def test_authorize_thread_read_local_sharing_on_allows_colleague_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_profile_mode(monkeypatch, profile="core", auth_mode="local", colleague_sharing=True)
    meta = {"user_id": "owner-b", "workspace_owner_id": "owner-b", "workspace_id": "ws-b"}
    monkeypatch.setattr(
        sharing_hooks.conv_db,
        "get_thread_auth_meta",
        create_autospec(sharing_hooks.conv_db.get_thread_auth_meta, return_value=meta),
    )
    req_stub = create_autospec(dalton_sharing.require_thread_access, return_value="owner-b")
    monkeypatch.setattr(dalton_sharing, "require_thread_access", req_stub)
    ta_stub = create_autospec(_async_ta, return_value=Access("owner-b"))

    await sharing_hooks.authorize_thread_read(
        "th-1", "caller-a", thread_access_fn=ta_stub
    )
    req_stub.assert_awaited_once_with("th-1", "caller-a", channel="web", need="read")
    ta_stub.assert_not_awaited()


@pytest.mark.asyncio
async def test_authorize_thread_seen_preserves_meta_and_skips_for_colleague(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_profile_mode(monkeypatch, profile="core", auth_mode="local", colleague_sharing=True)
    owner_meta = {"user_id": "owner-a", "platform": "group_chat"}
    monkeypatch.setattr(
        sharing_hooks.conv_db,
        "get_thread_auth_meta",
        create_autospec(sharing_hooks.conv_db.get_thread_auth_meta, return_value=owner_meta),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "require_thread_access",
        create_autospec(dalton_sharing.require_thread_access, return_value="owner-a"),
    )
    ta_stub = create_autospec(_async_ta, return_value=Access("owner-a"))

    # Owner path preserves meta for is_group_chat(meta).
    meta, access, skip = await sharing_hooks.authorize_thread_seen(
        "th-1", "owner-a", meta=owner_meta, thread_access_fn=ta_stub
    )
    assert meta is owner_meta
    assert access is None
    assert skip is None

    # Colleague reader skips advancing owner's cursor.
    meta2, access2, skip2 = await sharing_hooks.authorize_thread_seen(
        "th-1", "colleague-b", meta=owner_meta, thread_access_fn=ta_stub
    )
    assert meta2 is owner_meta
    assert access2 is None
    assert skip2 == {"last_seen_run_seq": 0, "latest_run_seq": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["supabase", "local"])
async def test_authorize_thread_seen_sharing_off_blocks_cross_user_thread(
    monkeypatch: pytest.MonkeyPatch,
    auth_mode: str,
) -> None:
    _set_profile_mode(monkeypatch, profile="core", auth_mode=auth_mode, colleague_sharing=False)
    meta = {
        "user_id": "caller-a",
        "thread_user_id": "caller-a",
        "workspace_owner_id": "owner-b",
        "workspace_id": "ws-b",
        "is_shareable_thread": True,
        "has_personal_integration_data": False,
    }
    monkeypatch.setattr(
        dalton_sharing.conv_db,
        "get_thread_auth_meta",
        create_autospec(dalton_sharing.conv_db.get_thread_auth_meta, return_value=meta),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, return_value="internal"),
    )
    ta_stub = create_autospec(_async_ta, return_value=Access("caller-a"))

    with pytest.raises(HTTPException) as exc:
        await sharing_hooks.authorize_thread_seen(
            "th-cross", "caller-a", meta=meta, thread_access_fn=ta_stub
        )
    assert exc.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["supabase", "local"])
async def test_authorize_thread_write_preserves_personal_private_404(
    monkeypatch: pytest.MonkeyPatch,
    auth_mode: str,
) -> None:
    _set_profile_mode(monkeypatch, profile="core", auth_mode=auth_mode, colleague_sharing=False)
    meta = {
        "user_id": "owner-a",
        "thread_user_id": "owner-a",
        "workspace_owner_id": "owner-a",
        "workspace_id": "ws-a",
        "workspace_config": {},
        "has_personal_integration_data": True,
    }
    monkeypatch.setattr(
        sharing_hooks.membership,
        "teams_door_open",
        create_autospec(sharing_hooks.membership.teams_door_open, return_value=False),
    )
    rto_stub = create_autospec(auth_api.require_thread_owner, return_value=None)
    monkeypatch.setattr(auth_api, "require_thread_owner", rto_stub)
    ta_stub = create_autospec(_async_ta, return_value=Access("caller-b"))

    with pytest.raises(HTTPException) as exc:
        await sharing_hooks.authorize_thread_write_or_share(
            "th-priv", "caller-b", meta=meta, thread_access_fn=ta_stub
        )
    assert exc.value.status_code == 404
    rto_stub.assert_not_awaited()

    # Non-private foreign thread proceeds to require_thread_owner.
    public_meta = {**meta, "has_personal_integration_data": False}
    res = await sharing_hooks.authorize_thread_write_or_share(
        "th-pub", "caller-b", meta=public_meta, thread_access_fn=ta_stub
    )
    assert isinstance(res, Access)
    assert res.owner_id == "caller-b"
    rto_stub.assert_awaited_once_with("th-pub", "caller-b")


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["supabase", "local"])
@pytest.mark.parametrize("colleague_sharing", [False, True])
async def test_authorize_thread_write_blocks_foreign_home_stand_in_404(
    monkeypatch: pytest.MonkeyPatch,
    auth_mode: str,
    colleague_sharing: bool,
) -> None:
    _set_profile_mode(
        monkeypatch,
        profile="core",
        auth_mode=auth_mode,
        colleague_sharing=colleague_sharing,
    )
    stand_in_ws_id = get_home_stand_in_id("owner-b")
    meta = {
        "user_id": "caller-a",
        "thread_user_id": "caller-a",
        "workspace_owner_id": "owner-b",
        "workspace_id": stand_in_ws_id,
        "workspace_config": {},
        "has_personal_integration_data": False,
    }
    monkeypatch.setattr(
        sharing_hooks.membership,
        "teams_door_open",
        create_autospec(sharing_hooks.membership.teams_door_open, return_value=False),
    )
    rto_stub = create_autospec(auth_api.require_thread_owner, return_value=None)
    monkeypatch.setattr(auth_api, "require_thread_owner", rto_stub)

    with pytest.raises(HTTPException) as exc:
        await threads_crud._authorize_thread_write("th-standin", "caller-a", meta=meta)
    assert exc.value.status_code == 404
    rto_stub.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["supabase", "local"])
async def test_cos_filter_sharing_off_blocks_without_db_lookup_and_keeps_web_list(
    monkeypatch: pytest.MonkeyPatch,
    auth_mode: str,
) -> None:
    _set_profile_mode(monkeypatch, profile="core", auth_mode=auth_mode, colleague_sharing=False)
    list_stub = create_autospec(dalton_sharing.list_colleague_cos_workspaces, return_value=[])
    monkeypatch.setattr(dalton_sharing, "list_colleague_cos_workspaces", list_stub)

    executed: list[tuple[str, Any]] = []
    monkeypatch.setattr(threads_read.pool, "get_db_connection", _autospec_db_pool(executed))

    # channel="web" must NOT add the CoS workspace filter (§9 item 2).
    await threads_read.get_threads_for_user("caller-a", channel="web")
    web_count_sql, web_count_params = executed[0]
    assert "AND w.user_id = %s" not in web_count_sql
    assert "ANY(%s::uuid[])" not in web_count_sql
    assert web_count_params == ("caller-a", "caller-a", "caller-a", "caller-a")

    # channel="cos" MUST add AND w.user_id = %s without calling list_colleague_cos_workspaces.
    executed.clear()
    await threads_read.get_threads_for_user("caller-a", channel="cos")
    cos_count_sql, cos_count_params = executed[0]
    assert "AND w.user_id = %s" in cos_count_sql
    assert cos_count_params == ("caller-a", "caller-a", "caller-a", "caller-a", "caller-a")
    list_stub.assert_not_awaited()

    # get_recent_threads_for_user (CoS-only) MUST also add AND w.user_id = %s.
    executed.clear()
    await threads_read.get_recent_threads_for_user("caller-a")
    recent_sql, recent_params = executed[0]
    assert "AND w.user_id = %s" in recent_sql
    assert recent_params == ("caller-a", None, "caller-a", 5)
    list_stub.assert_not_awaited()


@pytest.mark.asyncio
async def test_cos_filter_local_sharing_on_queries_visible_colleague_workspaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_profile_mode(monkeypatch, profile="core", auth_mode="local", colleague_sharing=True)
    ws_id = "11111111-1111-1111-1111-111111111111"
    list_stub = create_autospec(
        dalton_sharing.list_colleague_cos_workspaces,
        return_value=[{"workspace_id": ws_id}],
    )
    monkeypatch.setattr(dalton_sharing, "list_colleague_cos_workspaces", list_stub)

    sql, params = await sharing_hooks.cos_visible_workspace_filter("caller-a")
    assert sql == " AND (w.user_id = %s OR w.workspace_id = ANY(%s::uuid[]))"
    assert params == ["caller-a", [ws_id]]
    list_stub.assert_awaited_once_with("caller-a")


@pytest.mark.asyncio
async def test_authorize_workspace_read_for_listing_local_sharing_and_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = {"workspace_id": "ws-b", "user_id": "owner-b", "config": {}}
    db_get_stub = create_autospec(_async_get_ws, return_value=ws)
    wa_stub = create_autospec(_async_wa, return_value=Access("owner-b"))

    # Sharing off -> direct workspace_access_fn
    _set_profile_mode(monkeypatch, profile="core", auth_mode="local", colleague_sharing=False)
    res_ws, owner_filter = await sharing_hooks.authorize_workspace_read_for_listing(
        ws, "ws-b", "caller-a", db_get_workspace=db_get_stub, workspace_access_fn=wa_stub
    )
    assert res_ws is ws
    assert owner_filter is None
    wa_stub.assert_awaited_once_with(ws, "caller-a")

    # Sharing on + dispatch on + hidden workspace + caller has threads -> owner_filter=caller-a
    _set_profile_mode(
        monkeypatch, profile="core", auth_mode="local", colleague_sharing=True, dispatch=True
    )
    monkeypatch.setattr(
        dalton_sharing,
        "require_workspace_access",
        create_autospec(
            dalton_sharing.require_workspace_access,
            side_effect=HTTPException(status_code=404, detail="Workspace not found"),
        ),
    )
    monkeypatch.setattr(
        sharing_hooks.conv_db,
        "user_has_threads_in_workspace",
        create_autospec(sharing_hooks.conv_db.user_has_threads_in_workspace, return_value=True),
    )
    res_ws2, owner_filter2 = await sharing_hooks.authorize_workspace_read_for_listing(
        ws, "ws-b", "caller-a", db_get_workspace=db_get_stub, workspace_access_fn=wa_stub
    )
    assert res_ws2 is ws
    assert owner_filter2 == "caller-a"

    # Sharing on + dispatch off + hidden workspace -> propagates 404
    _set_profile_mode(
        monkeypatch, profile="core", auth_mode="local", colleague_sharing=True, dispatch=False
    )
    with pytest.raises(HTTPException) as exc:
        await sharing_hooks.authorize_workspace_read_for_listing(
            ws, "ws-b", "caller-a", db_get_workspace=db_get_stub, workspace_access_fn=wa_stub
        )
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_authorize_thread_write_foreign_home_403_defers_to_owner_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A foreign Home's 403 lets require_thread_owner answer (404 for an external caller)."""
    _set_profile_mode(monkeypatch, profile="core", auth_mode="local", colleague_sharing=True)
    meta = {
        "user_id": "owner-b",
        "thread_user_id": "owner-b",
        "workspace_owner_id": "owner-b",
        "workspace_id": "ws-home-b",
        "workspace_config": {},
        "has_personal_integration_data": False,
    }
    monkeypatch.setattr(
        sharing_hooks.membership,
        "teams_door_open",
        create_autospec(sharing_hooks.membership.teams_door_open, return_value=False),
    )
    monkeypatch.setattr(
        sharing_hooks.dalton_sharing,
        "_guard_thread_not_foreign_home_stand_in",
        create_autospec(
            sharing_hooks.dalton_sharing._guard_thread_not_foreign_home_stand_in,
            side_effect=HTTPException(status_code=403, detail="Forbidden"),
        ),
    )
    rto_stub = create_autospec(
        auth_api.require_thread_owner,
        side_effect=HTTPException(status_code=404, detail="Thread not found"),
    )
    monkeypatch.setattr(auth_api, "require_thread_owner", rto_stub)

    with pytest.raises(HTTPException) as exc:
        await threads_crud._authorize_thread_write("th-home-b", "external-a", meta=meta)
    assert exc.value.status_code == 404
    rto_stub.assert_awaited_once_with("th-home-b", "external-a")
