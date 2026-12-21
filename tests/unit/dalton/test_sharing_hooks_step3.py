"""Step 3 regression tests: workspace detail, files, uploads, delete second gate, external 404."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any
from unittest.mock import create_autospec
from uuid import UUID

import pytest
from fastapi import HTTPException

from harness.core.sandbox.sandbox import Sandbox
from src.config import settings as app_settings
from src.dalton import sharing as dalton_sharing
from src.dalton import sharing_hooks
from src.dalton.services import chat_uploads
from src.server.app.workspace_files import crud as ws_files_crud
from src.server.app.workspace_files import uploads as ws_uploads
from src.server.database import workspace as ws_db
from src.server.services import workspace_files as ws_files_svc
from src.server.services.shared_workspaces import access as sw_access
from src.server.services.shared_workspaces.access import Access
from src.server.services.store_multipart import DIRECT_UPLOAD_MIN_BYTES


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


def _make_wa_stub():
    async def _impl(w: dict[str, Any] | None, uid: str, *, manage: bool = False) -> Access:
        if not w:
            raise HTTPException(status_code=404, detail="Workspace not found")
        if w.get("user_id") != uid:
            raise HTTPException(status_code=403, detail="Forbidden")
        return Access(uid)

    return create_autospec(sw_access.workspace_access, side_effect=_impl)


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["supabase", "local"])
@pytest.mark.parametrize("colleague_sharing", [False, True])
async def test_external_member_gets_404_on_foreign_workspace_routes(
    monkeypatch: pytest.MonkeyPatch,
    auth_mode: str,
    colleague_sharing: bool,
) -> None:
    _set_profile_mode(
        monkeypatch, profile="core", auth_mode=auth_mode, colleague_sharing=colleague_sharing
    )
    ws_id = "22222222-2222-4222-8222-222222222222"
    ws = {"workspace_id": ws_id, "user_id": "owner-b", "status": "running", "config": {}}
    wa_stub = _make_wa_stub()
    get_ws_stub = create_autospec(ws_db.get_workspace, return_value=None)
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, return_value="external"),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "require_team_reader",
        create_autospec(dalton_sharing.require_team_reader, return_value="ext-u"),
    )
    monkeypatch.setattr(
        dalton_sharing.ws_db,
        "get_workspace",
        create_autospec(dalton_sharing.ws_db.get_workspace, return_value=ws),
    )

    with pytest.raises(HTTPException) as exc_detail:
        await sharing_hooks.authorize_workspace_detail(
            ws, ws_id, "ext-u", db_get_workspace=get_ws_stub, workspace_access_fn=wa_stub
        )
    assert exc_detail.value.status_code == 404

    with pytest.raises(HTTPException) as exc_files:
        await sharing_hooks.authorize_workspace_files_read(
            ws, "ext-u", workspace_access_fn=wa_stub
        )
    assert exc_files.value.status_code == 404

    with pytest.raises(HTTPException) as exc_comp:
        await sharing_hooks.authorize_workspace_on_computer(
            ws, ws_id, "ext-u", need="read", workspace_access_fn=wa_stub
        )
    assert exc_comp.value.status_code == 404


@pytest.mark.asyncio
async def test_demoted_external_member_gets_404_not_thread_only_on_workspace_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In Core local mode with sharing and dispatch enabled, a user who started a thread
    in owner-b's workspace and was later demoted to external must get 404 (no thread_only)."""
    _set_profile_mode(
        monkeypatch, profile="core", auth_mode="local", colleague_sharing=True, dispatch=True
    )
    ws_id = "22222222-2222-4222-8222-222222222222"
    ws = {"workspace_id": ws_id, "user_id": "owner-b", "name": "Secret", "status": "running", "config": {}}
    wa_stub = _make_wa_stub()
    get_ws_stub = create_autospec(ws_db.get_workspace, return_value=ws)
    has_threads_stub = create_autospec(
        sharing_hooks.conv_db.user_has_threads_in_workspace, return_value=True
    )
    monkeypatch.setattr(
        sharing_hooks.conv_db, "user_has_threads_in_workspace", has_threads_stub
    )
    monkeypatch.setattr(
        dalton_sharing,
        "require_team_reader",
        create_autospec(dalton_sharing.require_team_reader, return_value="ext-u"),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, return_value="external"),
    )
    monkeypatch.setattr(
        dalton_sharing.ws_db,
        "get_workspace",
        create_autospec(dalton_sharing.ws_db.get_workspace, return_value=ws),
    )

    with pytest.raises(HTTPException) as exc:
        await sharing_hooks.authorize_workspace_detail(
            ws, ws_id, "ext-u", db_get_workspace=get_ws_stub, workspace_access_fn=wa_stub
        )
    assert exc.value.status_code == 404
    has_threads_stub.assert_not_awaited()


@pytest.mark.asyncio
async def test_full_upload_route_rejected_after_sharing_turned_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Start direct upload via begin_workspace_upload while sharing is on (web=rw),
    then disable sharing and call /parts and /complete with the returned upload_id:
    both must return 403 without reading the upload row."""
    ws_id = "22222222-2222-4222-8222-222222222222"
    ws = {
        "workspace_id": ws_id,
        "user_id": "owner-b",
        "status": "running",
        "config": {},
        "sandbox_id": "sbx-1",
        "computer_root_dir": "/home/workspace",
        "dir_name": "ws-b",
        "previous_dir_names": [],
        "previous_root_dirs": [],
    }
    orig_gut = dalton_sharing.get_user_tier
    _set_profile_mode(monkeypatch, profile="core", auth_mode="local", colleague_sharing=True)
    monkeypatch.setattr(
        ws_files_svc,
        "db_get_workspace",
        create_autospec(ws_files_svc.db_get_workspace, return_value=ws),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "require_team_reader",
        create_autospec(dalton_sharing.require_team_reader, return_value="caller-a"),
    )
    monkeypatch.setattr(
        dalton_sharing, "get_user_tier", create_autospec(orig_gut, return_value="internal")
    )
    monkeypatch.setattr(
        dalton_sharing,
        "classify_owner_tier",
        create_autospec(dalton_sharing.classify_owner_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_workspace_sharing",
        create_autospec(
            dalton_sharing.get_workspace_sharing,
            return_value={"web_access": "rw", "cos_access": "hidden"},
        ),
    )

    sandbox = create_autospec(Sandbox, instance=True)
    sandbox.sandbox_id = "sbx-1"
    sandbox.working_dir = "/home/workspace"

    @asynccontextmanager
    async def _acq(wid: str, uid: str, cause: str = "files"):
        yield sandbox, ws

    @asynccontextmanager
    async def _open_upload(key: str, content_type: str = "application/octet-stream"):
        yield "store-up-1"

    monkeypatch.setattr(
        ws_uploads,
        "acquire_sandbox_to_change",
        create_autospec(ws_uploads.acquire_sandbox_to_change, side_effect=_acq),
    )
    monkeypatch.setattr(
        ws_uploads, "direct_available", create_autospec(ws_uploads.direct_available, return_value=True)
    )
    monkeypatch.setattr(
        ws_uploads,
        "contained_target",
        create_autospec(ws_uploads.contained_target, return_value="/home/workspace/ws-b/big.bin"),
    )
    monkeypatch.setattr(
        ws_uploads, "free_disk_bytes", create_autospec(ws_uploads.free_disk_bytes, return_value=10**12)
    )
    monkeypatch.setattr(
        ws_uploads, "opened_upload", create_autospec(ws_uploads.opened_upload, side_effect=_open_upload)
    )
    monkeypatch.setattr(
        ws_uploads.db,
        "create_upload",
        create_autospec(
            ws_uploads.db.create_upload,
            return_value={
                "part_size": 8 * 1024 * 1024,
                "part_count": 2,
                "expires_at": datetime.now(timezone.utc),
            },
        ),
    )

    started = await ws_uploads.begin_workspace_upload(
        ws_id,
        "caller-a",
        ws_uploads.BeginUploadRequest(path="big.bin", size=DIRECT_UPLOAD_MIN_BYTES + 1),
    )
    upload_id = UUID(started["upload_id"])

    # Disable colleague sharing and verify /parts & /complete fail closed with 403
    _set_profile_mode(monkeypatch, profile="core", auth_mode="local", colleague_sharing=False)
    get_upload_stub = create_autospec(ws_uploads.db.get_upload, return_value=None)
    monkeypatch.setattr(ws_uploads.db, "get_upload", get_upload_stub)

    with pytest.raises(HTTPException) as exc_parts:
        await ws_uploads.sign_workspace_upload_parts(
            ws_id,
            upload_id,
            "caller-a",
            ws_uploads.SignPartsRequest(part_numbers=[1]),
        )
    assert exc_parts.value.status_code == 403

    with pytest.raises(HTTPException) as exc_complete:
        await ws_uploads.complete_workspace_upload(ws_id, upload_id, "caller-a")
    assert exc_complete.value.status_code == 403
    get_upload_stub.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caller_tier,web_access,expected_status",
    [
        ("internal", "rw", None),
        ("internal", "ro", 403),
        ("internal", "hidden", 404),
        ("external", "rw", 404),
    ],
)
async def test_full_delete_route_local_sharing_on_dispatch_off(
    monkeypatch: pytest.MonkeyPatch,
    caller_tier: str,
    web_access: str,
    expected_status: int | None,
) -> None:
    """Call real DELETE /{workspace_id}/files route (passing both first and second gates)
    in Core local mode with sharing on and dispatch off."""
    _set_profile_mode(
        monkeypatch, profile="core", auth_mode="local", colleague_sharing=True, dispatch=False
    )
    ws_id = "22222222-2222-4222-8222-222222222222"
    ws_row = {
        "workspace_id": ws_id,
        "user_id": "owner-b",
        "status": "running",
        "config": {},
        "sandbox_id": "sbx-1",
        "computer_root_dir": "/home/workspace",
        "dir_name": "ws-b",
        "previous_dir_names": [],
        "previous_root_dirs": [],
    }
    monkeypatch.setattr(
        ws_files_svc,
        "db_get_workspace",
        create_autospec(ws_files_svc.db_get_workspace, return_value=ws_row),
    )
    monkeypatch.setattr(
        chat_uploads.db,
        "get_workspace_permission_row",
        create_autospec(chat_uploads.db.get_workspace_permission_row, return_value=ws_row),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "require_team_reader",
        create_autospec(dalton_sharing.require_team_reader, return_value="caller-a"),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, return_value=caller_tier),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "classify_owner_tier",
        create_autospec(dalton_sharing.classify_owner_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_workspace_sharing",
        create_autospec(
            dalton_sharing.get_workspace_sharing,
            return_value={"web_access": web_access, "cos_access": "hidden"},
        ),
    )
    monkeypatch.setattr(
        chat_uploads,
        "_match_retained_uploads_by_client_paths",
        create_autospec(chat_uploads._match_retained_uploads_by_client_paths, return_value=[]),
    )

    sandbox = create_autospec(Sandbox, instance=True)
    sandbox.sandbox_id = "sbx-1"
    sandbox.working_dir = "/home/workspace"
    sandbox.validate_path.return_value = True
    sandbox.execute_bash_command.return_value = {"success": True}

    @asynccontextmanager
    async def _noop_lock(path: str):
        yield

    sandbox.path_write_lock.side_effect = _noop_lock

    @asynccontextmanager
    async def _acq(wid: str, uid: str, cause: str = "files"):
        yield sandbox, ws_row

    monkeypatch.setattr(
        ws_files_crud,
        "acquire_sandbox_to_change",
        create_autospec(ws_files_crud.acquire_sandbox_to_change, side_effect=_acq),
    )
    monkeypatch.setattr(
        ws_files_crud,
        "contained_sandbox_paths",
        create_autospec(
            ws_files_crud.contained_sandbox_paths,
            return_value=["/home/workspace/ws-b/notes.md"],
        ),
    )

    if expected_status is None:
        result = await ws_files_crud.delete_workspace_files(
            workspace_id=ws_id,
            x_user_id="caller-a",
            body=ws_files_crud.DeleteFilesRequest(paths=["notes.md"]),
        )
        assert result["deleted"] == ["notes.md"]
        assert result["errors"] == []
    else:
        with pytest.raises(HTTPException) as exc:
            await ws_files_crud.delete_workspace_files(
                workspace_id=ws_id,
                x_user_id="caller-a",
                body=ws_files_crud.DeleteFilesRequest(paths=["notes.md"]),
            )
        assert exc.value.status_code == expected_status
