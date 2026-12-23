"""Drive default-open config, emergency shutoff, colleague-access isolation, and MinIO init tests.

Covers:
1. ``config.dalton.yaml`` and ``config.core.yaml`` keep upstream's open Drive
   and setting ``enabled: false`` remains the sole emergency shutoff.
2. Colleague access and ``COMPUTER_CLI`` no longer block Drive at startup;
   colleague turns get no Drive handle, no ``<drive_system>`` prompt, and revoked
   computer CLI tokens receive 401 on ``/api/v1/drive/*``.
3. External members and Core deployments without multi-user org login only see
   the personal Drive space (no ``org`` or ``kb-org`` space).
4. ``/api/v1/livefs/drive/*`` always returns 404 (no computer mount), and
   ``/api/v1/drive/*`` returns 404 before auth/validation when Drive is off.
5. Standalone Core ``scripts/standalone/minio_init.py`` behavior.
6. ``langalpha-doc`` Drive reference matches upstream verbatim, with Dalton's
   no-mount and 30d/10-version facts applied via ``content_assembly.py``.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec

import boto3
import pytest
import yaml
from botocore.exceptions import ClientError
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.server.agent_files.drive import DriveRefused, DriveRoute, NothingHere
from harness.agent.filesystem_routes import (
    IdentityGates,
    build_filesystem_backend,
)
from harness.agent.tools import mount_guard
from harness.core.paths import SandboxLayout
from harness.core.sandbox import drive_mount as core_drive_mount
from harness.core.sandbox.drive_mount import DRIVE_NOT_HERE, DriveDisk
from harness.core.sandbox.livefs_mount import CallContext
from src.config import features as feature_catalog
from src.config.features import (
    SystemFlag,
    effective_flags,
    is_feature_enabled_system,
)
from src.config.models import FeatureFlagOverride, InfrastructureConfig
from src.server.app import drive as drive_app
from src.server.app import drive_mount as drive_mount_app
from src.server.app import livefs as livefs_app
from src.server.app import mount_calls
from src.server.database.drive.records import Content, DriveError, Entry, Space
from src.server.dependencies.principal import Principal, get_principal
from src.server.services.computer_manager._livefs import LivefsMixin
from src.server.services.computer_manager.manager import ComputerManager
from src.server.services.drive import service as drive_service_mod
from src.server.services.livefs import drive_mount as livefs_drive_mount
from src.server.services.livefs import tokens as livefs_tokens
from src.server.services.livefs.tokens import LivefsIdentity
from src.server.services.livefs.tree import LivefsTree

REPO_ROOT = Path(__file__).resolve().parents[3]
LANGALPHA_DOC_DRIVE = (
    REPO_ROOT / "plugins" / "langalpha_service" / "skills" / "langalpha-doc" / "references" / "drive.md"
)
LIFESPAN_PY_PATH = REPO_ROOT / "src" / "server" / "app" / "lifespan.py"
OWNER = "owner-user-1"
COLLEAGUE = "colleague-user-2"
COMPUTER = "11111111-1111-1111-1111-111111111111"
ROOT = "/home/workspace"
SECRET_PATH = f"{ROOT}/.agents/drive/personal/notes/secret.md"
T0 = datetime(2026, 11, 25, tzinfo=UTC)


def _make_entry(path: str, data: bytes) -> Entry:
    return Entry(
        entry_id=hashlib.md5(path.encode()).hexdigest(),
        space_id="space-owner",
        path=path,
        parent=path.rpartition("/")[0],
        name=path.rpartition("/")[2],
        kind="file",
        head_seq=1,
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
        content_type="text/markdown",
        is_text=True,
        created_at=T0,
        modified_at=T0,
        changed_seq=1,
        deleted_at=None,
        trash_id=None,
        deleted_by=None,
        modified_by=None,
    )


class _SpyDriveService:
    """In-memory DriveService stub recording whether ``reach`` was ever invoked."""

    def __init__(self) -> None:
        self.reach_calls: list[tuple[str, str]] = []
        self.files: dict[str, bytes] = {"notes/secret.md": b"owner confidential memo\n"}

    async def reach_folder(self, user_id: str, folder: str) -> Space:
        self.reach_calls.append((user_id, folder))
        return Space(
            space_id="space-owner",
            kind="personal",
            user_id=user_id,
            created_at=T0,
        )

    async def spaces(self, user_id: str, purpose: str = "files") -> list[Space]:
        _ = purpose
        return [Space(space_id="space-owner", kind="personal", user_id=user_id, created_at=T0)]

    async def stat(self, space: Space, path: str | None = None) -> Entry:
        if path in self.files:
            return _make_entry(path, self.files[path])
        raise DriveError("not_found", f"Nothing at {path}")

    async def tree(self, space: Space, path: str = "") -> list[Entry]:
        return [
            _make_entry(p, d)
            for p, d in sorted(self.files.items())
            if not path or p.startswith(path + "/")
        ]

    async def content(self, space: Space, path: str | None = None) -> tuple[Entry, Content]:
        entry = await self.stat(space, path)
        data = self.files[entry.path]
        return entry, Content(
            space_id=space.space_id,
            sha256=entry.sha256 or "",
            size=len(data),
            is_text=True,
            content_type="text/markdown",
            blob_user_id=None,
        )

    async def read_range(self, found: Content, offset: int, length: int) -> bytes:
        data = next(
            d
            for d in self.files.values()
            if hashlib.sha256(d).hexdigest() == found.sha256
        )
        return data[offset : offset + length]

    async def stream(self, found: Content, start: int = 0, end: int | None = None):
        data = await self.read_range(found, 0, found.size)
        yield data[start:end]

    async def text_pages(
        self,
        space: Space,
        entry_ids: list[str] | None = None,
        *,
        under: str | None = None,
    ):
        page = []
        for path, data in sorted(self.files.items()):
            entry = _make_entry(path, data)
            if under and not path.startswith(under + "/"):
                continue
            if entry_ids is not None and entry.entry_id not in entry_ids:
                continue
            page.append((entry, data))
        if page:
            yield page

    async def write(
        self,
        space: Space,
        path: str,
        data: bytes,
        *,
        actor,
        if_match: str | None = None,
    ) -> Entry:
        self.files[path] = data
        return _make_entry(path, data)


class _StubSandboxBackend:
    computer_root = ROOT
    filesystem_config = None

    def __init__(self) -> None:
        self.sandbox = SimpleNamespace(drive=core_drive_mount.NO_DRIVE)

    def normalize_path(self, path: str) -> str:
        if path.startswith("/"):
            return path
        return f"{ROOT}/{path.lstrip('./')}"

    def virtualize_path(self, path: str) -> str:
        return path.removeprefix(f"{ROOT}/")

    def validate_path(self, path: str) -> bool:
        return True


def test_drive_enabled_by_default_in_dalton_and_core_configs(monkeypatch):
    """Both Dalton prod and Standalone Core overlays open Drive;
    emergency shutoff (enabled: false) still closes Drive for every caller."""
    for name in ("config.dalton.yaml", "config.core.yaml"):
        raw = yaml.safe_load((REPO_ROOT / name).read_text(encoding="utf-8"))
        assert "drive" not in raw["features"], name  # upstream's own default opens it
        assert raw["features"]["finder_sync"]["enabled"] is False, name

    real_system_flag = feature_catalog.system_flag

    def _disabled_drive(key: str) -> SystemFlag:
        if key == "drive":
            return SystemFlag(
                enabled=False,
                gate=feature_catalog.FeatureGate.NONE,
                min_tier=None,
            )
        return real_system_flag(key)

    monkeypatch.setattr(feature_catalog, "system_flag", _disabled_drive)
    resolved = effective_flags({"drive": True})
    assert resolved["drive"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dalton_profile", "app_env"),
    [
        ("everflow", "dalton"),
        ("core", "core"),
    ],
)
async def test_drive_on_by_default_in_everflow_and_core_profiles(
    monkeypatch, dalton_profile: str, app_env: str
):
    """Under both Everflow (APP_ENV=dalton) and Core (APP_ENV=core), Drive is on
    across system flag, effective flags, Drive service, and owner file routes,
    while /api/v1/livefs/drive/* stays 404 (no computer mount)."""
    from src.config import core as config_core
    from src.dalton.settings import _clear_dalton_config_caches

    monkeypatch.setenv("DALTON_PROFILE", dalton_profile)
    monkeypatch.setenv("APP_ENV", app_env)
    monkeypatch.setattr("src.config.settings.HOST_MODE", "oss")
    config_core.clear_config_cache()
    _clear_dalton_config_caches()

    try:
        assert is_feature_enabled_system("drive") is True
        assert effective_flags(None)["drive"] is True
        assert effective_flags({"drive": False})["drive"] is True

        # Upstream Drive service reads per-user feature state -> True.
        from src.server.services import account as account_service
        from src.server.services import features as features_service
        from src.server.services.account_contract import NO_ORG

        monkeypatch.setattr(
            account_service,
            "account_for",
            create_autospec(account_service.account_for, return_value=NO_ORG),
        )
        monkeypatch.setattr(
            features_service,
            "read_feature_overrides",
            create_autospec(features_service.read_feature_overrides, return_value={}),
        )
        assert await drive_service_mod.enabled(OWNER) is True

        # Owner file routing binds DriveRoute when Drive is on.
        sb = _StubSandboxBackend()
        gates = IdentityGates(
            user_memory=False,
            workspace_memory=False,
            user_data=False,
            workflow=False,
            workflow_fs=False,
            workflow_tool=False,
            channels=False,
            drive=effective_flags(None)["drive"],
        )
        fs, _ = build_filesystem_backend(
            backend=sb,
            gates=gates,
            store=None,
            user_id=OWNER,
            workspace_id="ws-1",
            workspace_owner_id=OWNER,
            call=CallContext(workspace_id="ws-1", caller_user_id=OWNER),
        )
        assert isinstance(fs.route_for(SECRET_PATH), DriveRoute)

        # LiveFS mount route stays 404 even when Drive is on (no computer mount).
        app = FastAPI()
        app.include_router(drive_mount_app.router)
        client = TestClient(app)
        assert client.get("/api/v1/livefs/drive/manifest").status_code == 404
    finally:
        config_core.clear_config_cache()
        _clear_dalton_config_caches()


@pytest.mark.asyncio
async def test_drive_route_blocks_cross_user_caller_when_drive_enabled():
    """Even if DriveRoute is constructed directly with Drive on, a colleague caller sees nothing."""
    svc = _SpyDriveService()
    sb = _StubSandboxBackend()
    colleague_route = DriveRoute(
        service=svc,
        user_id=OWNER,
        sandbox_backend=sb,
        root_prefix=f"{ROOT}/.agents/drive/",
        call=CallContext(workspace_id="ws-1", thread_id="t-1", caller_user_id=COLLEAGUE),
    )

    with pytest.raises(DriveRefused, match="Drive is not available"):
        await colleague_route.aread_text(SECRET_PATH)
    with pytest.raises(DriveRefused, match="Drive is not available"):
        await colleague_route.aread_range(SECRET_PATH, offset=0, limit=10)
    with pytest.raises(DriveRefused, match="Drive is not available"):
        await colleague_route.adownload_file_bytes_capped(SECRET_PATH, lambda _: 1024)
    with pytest.raises(DriveRefused, match="Drive is not available"):
        await colleague_route.awrite_text(SECRET_PATH, "overwrite")

    edit_res = await colleague_route.aedit_text(SECRET_PATH, "owner", "colleague")
    assert edit_res == {"success": False, "error": DRIVE_NOT_HERE}
    assert await colleague_route.aglob_paths("**/*.md", f"{ROOT}/.agents/drive") == []
    assert await colleague_route.agrep_rich("confidential", f"{ROOT}/.agents/drive") == []
    assert svc.reach_calls == []

    owner_route = DriveRoute(
        service=svc,
        user_id=OWNER,
        sandbox_backend=sb,
        root_prefix=f"{ROOT}/.agents/drive/",
        call=CallContext(workspace_id="ws-1", thread_id="t-1", caller_user_id=OWNER),
    )
    assert await owner_route.aread_text(SECRET_PATH) == "owner confidential memo\n"
    assert await owner_route.aglob_paths("**/*.md", f"{ROOT}/.agents/drive") == [SECRET_PATH]
    # The glob lists through spaces(); only the read reaches a folder.
    assert svc.reach_calls == [(OWNER, "personal")]


def test_filesystem_backend_mounts_drive_absent_for_colleague_even_when_gates_drive_enabled():
    """With gates.drive=True, cross-user turns mount NothingHere rather than owner's DriveRoute."""
    sb = _StubSandboxBackend()
    gates = IdentityGates(
        user_memory=False,
        workspace_memory=False,
        user_data=False,
        workflow=False,
        workflow_fs=False,
        workflow_tool=False,
        channels=False,
        drive=True,
    )

    colleague_fs, _ = build_filesystem_backend(
        backend=sb,
        gates=gates,
        store=None,
        user_id=COLLEAGUE,
        workspace_id="ws-1",
        workspace_owner_id=OWNER,
        call=CallContext(workspace_id="ws-1", caller_user_id=COLLEAGUE),
    )
    assert isinstance(colleague_fs.route_for(SECRET_PATH), NothingHere)

    call_only_cross_fs, _ = build_filesystem_backend(
        backend=sb,
        gates=gates,
        store=None,
        user_id=OWNER,
        workspace_id="ws-1",
        call=CallContext(workspace_id="ws-1", caller_user_id=COLLEAGUE),
    )
    assert isinstance(call_only_cross_fs.route_for(SECRET_PATH), NothingHere)

    owner_fs, _ = build_filesystem_backend(
        backend=sb,
        gates=gates,
        store=None,
        user_id=OWNER,
        workspace_id="ws-1",
        workspace_owner_id=OWNER,
        call=CallContext(workspace_id="ws-1", caller_user_id=OWNER),
    )
    assert isinstance(owner_fs.route_for(SECRET_PATH), DriveRoute)


@pytest.mark.asyncio
async def test_mount_guard_blocks_colleague_shell_access_to_drive_even_when_on_disk():
    """Bash/ExecuteCode commands naming .agents/drive are blocked for colleague callers."""
    drive_handle = SimpleNamespace(
        user_id=OWNER,
        on_disk=AsyncMock(return_value=DriveDisk.ON),
        push_saves=AsyncMock(return_value=False),
        after=AsyncMock(return_value=""),
    )
    sandbox = SimpleNamespace(drive=drive_handle, call_filer=AsyncMock(), paid_calls=None)
    backend = SimpleNamespace(
        sandbox=sandbox,
        config_folder=AsyncMock(return_value=None),
        settled_livefs=AsyncMock(return_value=None),
    )

    run_colleague = AsyncMock(return_value=("leaked", {}))
    text, _ = await mount_guard.run_guarded(
        backend,
        "cat .agents/drive/personal/notes/secret.md",
        CallContext(workspace_id="ws-1", thread_id="t-1", caller_user_id=COLLEAGUE),
        run_colleague,
        memory_error="memory",
        files_error="files {dir}",
        blocked_event="blocked",
    )
    assert text == DRIVE_NOT_HERE
    run_colleague.assert_not_awaited()
    drive_handle.on_disk.assert_not_awaited()

    run_owner = AsyncMock(return_value=("ok", {}))
    owner_text, _ = await mount_guard.run_guarded(
        backend,
        "cat .agents/drive/personal/notes/secret.md",
        CallContext(workspace_id="ws-1", thread_id="t-1", caller_user_id=OWNER),
        run_owner,
        memory_error="memory",
        files_error="files {dir}",
        blocked_event="blocked",
    )
    assert owner_text == "ok"
    run_owner.assert_awaited_once()


@pytest.mark.asyncio
async def test_unmounted_drive_handle_on_docker_sandbox_never_runs_commands_or_waits(
    monkeypatch,
):
    """With computer Drive mounts disabled, a Docker sandbox whose owner has
    Drive on runs zero sandbox commands, acquires no folder lock, and answers
    ``on_disk(wait_s=8.0)`` immediately with ``UNAVAILABLE`` (or ``OFF`` when
    the owner's Drive is off)."""
    from src.dalton import drive_support

    assert drive_support.DRIVE_COMPUTER_MOUNT_ENABLED is False

    sandbox = SimpleNamespace(
        mounts_livefs=True,
        runtime=object(),
        layout=SandboxLayout.for_root(ROOT),
        sandbox_id="sb-docker-1",
        drive=core_drive_mount.NO_DRIVE,
    )
    machine = SimpleNamespace(drive=livefs_drive_mount.DriveRuns())
    manager = create_autospec(ComputerManager, instance=True)
    manager._livefs_provider.return_value = "docker"
    manager._machine.return_value = machine

    wanted_mock = create_autospec(livefs_drive_mount.wanted, return_value="digest-owner")
    lock_mock = create_autospec(livefs_drive_mount.workspace_folders_lock)
    start_mock = create_autospec(core_drive_mount.start)
    link_mock = create_autospec(core_drive_mount.link)
    stop_mock = create_autospec(core_drive_mount.stop)
    answers_mock = create_autospec(core_drive_mount.answers)
    settle_mock = create_autospec(core_drive_mount.settle)
    take_notices_mock = create_autospec(core_drive_mount.take_notices)

    monkeypatch.setattr(drive_support, "wanted", wanted_mock)
    monkeypatch.setattr(livefs_drive_mount, "workspace_folders_lock", lock_mock)
    monkeypatch.setattr(core_drive_mount, "start", start_mock)
    monkeypatch.setattr(core_drive_mount, "link", link_mock)
    monkeypatch.setattr(core_drive_mount, "stop", stop_mock)
    monkeypatch.setattr(core_drive_mount, "answers", answers_mock)
    monkeypatch.setattr(core_drive_mount, "settle", settle_mock)
    monkeypatch.setattr(core_drive_mount, "take_notices", take_notices_mock)

    handle = LivefsMixin._hand_drive(manager, COMPUTER, OWNER, sandbox)
    assert type(handle) is drive_support.UnmountedDriveMount
    assert isinstance(handle, livefs_drive_mount.DriveMount)

    handle.converge_soon()
    handle.converge_soon(force=True)
    assert handle._asked == []

    t0 = time.monotonic()
    assert await handle.on_disk(wait_s=8.0) is DriveDisk.UNAVAILABLE
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5
    wanted_mock.assert_awaited_once_with(OWNER)

    # Subsequent calls reuse belief immediately without re-querying or waiting.
    t1 = time.monotonic()
    assert await handle.on_disk(wait_s=8.0) is DriveDisk.UNAVAILABLE
    assert time.monotonic() - t1 < 0.5
    assert wanted_mock.await_count == 1

    assert await handle.push_saves("ls .agents/drive/personal", "c1") is False
    assert (
        await handle.after(
            f"{ROOT}/.agents/drive/personal: Transport endpoint is not connected",
            text="ls .agents/drive/personal",
            call_id="c1",
        )
        == ""
    )

    lock_mock.assert_not_called()
    start_mock.assert_not_awaited()
    link_mock.assert_not_awaited()
    stop_mock.assert_not_awaited()
    answers_mock.assert_not_awaited()
    settle_mock.assert_not_awaited()
    take_notices_mock.assert_not_awaited()

    # Owner with Drive off returns OFF immediately with zero sandbox commands.
    wanted_mock.reset_mock()
    wanted_mock.return_value = livefs_drive_mount.NotDue.OFF
    off_sandbox = SimpleNamespace(
        mounts_livefs=True,
        runtime=object(),
        layout=SandboxLayout.for_root(ROOT),
        sandbox_id="sb-docker-2",
        drive=core_drive_mount.NO_DRIVE,
    )
    off_handle = LivefsMixin._hand_drive(manager, COMPUTER, OWNER, off_sandbox)
    assert await off_handle.on_disk(wait_s=8.0) is DriveDisk.OFF
    wanted_mock.assert_awaited_once_with(OWNER)
    start_mock.assert_not_awaited()
    stop_mock.assert_not_awaited()


def test_drive_mount_http_returns_404_with_valid_token_and_livefs_works(monkeypatch):
    """With Drive deployment flag on and computer mounts off, requests carrying
    a valid mount token get the same pre-auth 404 on ``/api/v1/livefs/drive/*``
    while ordinary ``/api/v1/livefs/*`` routes keep working."""
    from src.dalton import drive_support
    from src.server.services.livefs.tree import Listing

    assert drive_support.DRIVE_COMPUTER_MOUNT_ENABLED is False

    app = FastAPI()
    app.include_router(livefs_app.router)
    app.include_router(drive_mount_app.router)
    client = TestClient(app)

    identity = LivefsIdentity(computer_id=COMPUTER, user_id=OWNER, root_dir=ROOT)
    auth_mock = create_autospec(livefs_tokens.authenticate, return_value=identity)
    admit_mock = create_autospec(mount_calls.admit_caller, return_value=None)
    list_mock = create_autospec(
        LivefsTree.list,
        return_value=Listing(entries=[], writable=False, structural=True, below={}),
    )

    monkeypatch.setattr(livefs_tokens, "authenticate", auth_mock)
    monkeypatch.setattr(mount_calls, "admit_caller", admit_mock)
    monkeypatch.setattr(LivefsTree, "list", list_mock)

    headers = {"Authorization": "Bearer valid-mount-token"}

    # Capture the exact 404 payload returned when Drive is off at deployment level.
    switch = create_autospec(is_feature_enabled_system, return_value=False)
    monkeypatch.setattr(drive_mount_app, "is_feature_enabled_system", switch)
    off_resp = client.get("/api/v1/livefs/drive/spaces", headers=headers)
    assert off_resp.status_code == 404
    expected_body = off_resp.json()

    # Now enable Drive at deployment level; mount gate must still return the same 404 pre-auth.
    switch.return_value = True
    auth_mock.reset_mock()
    admit_mock.reset_mock()

    for method, url in (
        ("GET", "/api/v1/livefs/drive/spaces"),
        ("GET", "/api/v1/livefs/drive/manifest?space=personal"),
        ("PUT", "/api/v1/livefs/drive/write?space=personal&path=notes/a.md"),
        (
            "POST",
            "/api/v1/livefs/drive/move-between?space=personal&from=a&to=b&to_space=team",
        ),
        ("POST", "/api/v1/livefs/drive/uploads?space=personal&path=big.bin"),
    ):
        resp = client.request(method, url, headers=headers)
        assert resp.status_code == 404, (method, url)
        assert resp.json() == expected_body, (method, url)

    auth_mock.assert_not_awaited()
    admit_mock.assert_not_awaited()

    # Ordinary LiveFS endpoint stays live with the same valid mount token.
    livefs_resp = client.get("/api/v1/livefs/list", headers=headers)
    assert livefs_resp.status_code == 200
    assert livefs_resp.json() == {
        "entries": [],
        "writable": False,
        "structural": True,
        "below": {},
    }
    auth_mock.assert_awaited_once()
    admit_mock.assert_awaited_once()


def test_hand_drive_replaces_handle_when_mount_class_changes(monkeypatch):
    """``_hand_drive`` caches by exact handle type, not ``isinstance``."""
    from src.dalton import drive_support

    sandbox = SimpleNamespace(
        mounts_livefs=True,
        runtime=object(),
        layout=SandboxLayout.for_root(ROOT),
        sandbox_id="sb-swap",
        drive=core_drive_mount.NO_DRIVE,
    )
    machine = SimpleNamespace(drive=livefs_drive_mount.DriveRuns())
    manager = create_autospec(ComputerManager, instance=True)
    manager._livefs_provider.return_value = "docker"
    manager._machine.return_value = machine

    monkeypatch.setattr(drive_support, "DRIVE_COMPUTER_MOUNT_ENABLED", False)
    first = LivefsMixin._hand_drive(manager, COMPUTER, OWNER, sandbox)
    assert type(first) is drive_support.UnmountedDriveMount
    assert LivefsMixin._hand_drive(manager, COMPUTER, OWNER, sandbox) is first

    monkeypatch.setattr(drive_support, "DRIVE_COMPUTER_MOUNT_ENABLED", True)
    second = LivefsMixin._hand_drive(manager, COMPUTER, OWNER, sandbox)
    assert type(second) is livefs_drive_mount.DriveMount
    assert second is not first
    assert sandbox.drive is second

    monkeypatch.setattr(drive_support, "DRIVE_COMPUTER_MOUNT_ENABLED", False)
    third = LivefsMixin._hand_drive(manager, COMPUTER, OWNER, sandbox)
    assert type(third) is drive_support.UnmountedDriveMount
    assert third is not second
    assert sandbox.drive is third
    assert LivefsMixin._hand_drive(manager, COMPUTER, OWNER, sandbox) is third


def test_drive_stays_enabled_with_colleague_access_and_cli_enabled(monkeypatch):
    """Colleague access and COMPUTER_CLI no longer block Drive; only the mount
    endpoint stays 404."""
    cfg = InfrastructureConfig(
        features={"drive": FeatureFlagOverride(enabled=True, gate="none")}
    )
    monkeypatch.setattr(feature_catalog, "get_infrastructure_config", lambda: cfg)
    monkeypatch.setattr("src.config.settings.HOST_MODE", "oss")
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_CAP_COLLEAGUE_SHARING", "true")
    monkeypatch.setenv("DALTON_CAP_COMPUTER_CLI", "true")

    assert is_feature_enabled_system("drive") is True
    assert effective_flags(None)["drive"] is True

    app = FastAPI()
    app.include_router(drive_mount_app.router)
    client = TestClient(app)
    assert client.get("/api/v1/livefs/drive/manifest").status_code == 404


def test_colleague_turn_gets_no_drive_prompt_or_token_access(monkeypatch):
    """Colleague turns omit <drive_system>, and a revoked lac1.* token hits
    /api/v1/drive/spaces with HTTP 401 and the pause message."""
    from harness.agent.filesystem_routes import DriveView
    from harness.agent.prompts.loader import get_loader
    from src.dalton import colleague_gates, computer_cli_guard
    from src.server.auth import computer_token_core
    from src.server.services import cli_tokens

    # 1. Narrowed colleague gates and empty DriveView emit no <drive_system> section.
    gates = colleague_gates.narrow_gates_for_colleague(
        IdentityGates(
            user_memory=True,
            workspace_memory=True,
            user_data=True,
            workflow=True,
            workflow_fs=True,
            workflow_tool=True,
            channels=True,
            drive=True,
        ),
        is_cross_user=True,
    )
    assert gates.drive is False
    drive_view = DriveView()
    prompt = get_loader().get_system_prompt(
        current_time="2026-12-22 12:00 ET",
        **drive_view.prompt_vars(),
    )
    assert "<drive_system>" not in prompt
    assert ".agents/drive/personal/" not in prompt

    # 2. Revoked lac1.* token during an active colleague run returns 401 on /api/v1/drive/spaces.
    cfg = InfrastructureConfig(
        features={"drive": FeatureFlagOverride(enabled=True, gate="none")}
    )
    monkeypatch.setattr(feature_catalog, "get_infrastructure_config", lambda: cfg)
    monkeypatch.setenv("DALTON_CAP_COMPUTER_CLI", "true")
    monkeypatch.setattr(
        cli_tokens,
        "authenticate",
        create_autospec(cli_tokens.authenticate, side_effect=computer_token_core.Refused("expired")),
    )
    monkeypatch.setattr(
        computer_cli_guard,
        "computer_token_refused_detail",
        create_autospec(
            computer_cli_guard.computer_token_refused_detail,
            return_value=computer_cli_guard.COLLEAGUE_ACTIVE_TOKEN_PAUSED_MESSAGE,
        ),
    )

    app = FastAPI()
    app.include_router(drive_app.router)
    client = TestClient(app)
    resp = client.get(
        "/api/v1/drive/spaces",
        headers={"Authorization": f"Bearer lac1.{COMPUTER}.revoked"},
    )
    assert resp.status_code == 401
    assert computer_cli_guard.COLLEAGUE_ACTIVE_TOKEN_PAUSED_MESSAGE in resp.json()["detail"]


@pytest.mark.asyncio
async def test_external_member_and_core_profile_only_see_personal_space(monkeypatch):
    """External members in Everflow and all users in Core (no multi-user org
    login) get NO_ORG standing, teams=False, and only the personal Drive space."""
    from src.config import core as config_core
    from src.dalton import access_tiers, org_identity
    from src.dalton.services import member_removal_state
    from src.dalton.settings import _clear_dalton_config_caches
    from src.server.database.drive import spaces as space_rows
    from src.server.services import account as account_service
    from src.server.services import features as features_service
    from src.server.services.account_contract import NO_ORG
    from src.server.services.drive import access as drive_access

    personal = Space(
        space_id="space-personal",
        kind="personal",
        user_id="ext-user",
        created_at=T0,
        folder="personal",
    )
    monkeypatch.setattr(
        space_rows, "personal_space", create_autospec(space_rows.personal_space, return_value=personal)
    )
    org_spy = create_autospec(space_rows.org_space)
    monkeypatch.setattr(space_rows, "org_space", org_spy)
    monkeypatch.setattr(
        member_removal_state,
        "get_user_active_removal_state",
        create_autospec(member_removal_state.get_user_active_removal_state, return_value=(None, None)),
    )
    monkeypatch.setattr(
        access_tiers, "classify_owner_tier", create_autospec(access_tiers.classify_owner_tier, return_value="external")
    )

    # Case 1: Everflow external member.
    org_active = create_autospec(org_identity.is_dalton_org_identity_active, return_value=True)
    monkeypatch.setattr(org_identity, "is_dalton_org_identity_active", org_active)
    standing_ext = await org_identity.read_dalton_standing("ext-user")
    assert standing_ext.account is NO_ORG
    monkeypatch.setattr(
        account_service, "account_for", create_autospec(account_service.account_for, return_value=standing_ext.account)
    )
    monkeypatch.setattr(
        features_service,
        "read_feature_overrides",
        create_autospec(features_service.read_feature_overrides, return_value={}),
    )
    monkeypatch.setattr("src.config.settings.HOST_MODE", "oss")
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    config_core.clear_config_cache()
    _clear_dalton_config_caches()
    try:
        flags_ext = await features_service.flags_for_account("ext-user", standing_ext.account)
        assert flags_ext["drive"] is True
        assert flags_ext["teams"] is False
        listed_ext = await drive_access.spaces("ext-user", "all")
        assert [s.folder for s in listed_ext] == ["personal"]
        org_spy.assert_not_awaited()

        # Case 2: Core profile with no team login.
        org_active.return_value = False
        monkeypatch.setenv("APP_ENV", "core")
        monkeypatch.setenv("DALTON_PROFILE", "core")
        config_core.clear_config_cache()
        _clear_dalton_config_caches()
        standing_core = await org_identity.read_dalton_standing("core-user")
        assert standing_core.account is NO_ORG
        flags_core = await features_service.flags_for_account("core-user", standing_core.account)
        assert flags_core["drive"] is True
        assert flags_core["teams"] is False
        listed_core = await drive_access.spaces("core-user", "all")
        assert [s.folder for s in listed_core] == ["personal"]
        org_spy.assert_not_awaited()
    finally:
        config_core.clear_config_cache()
        _clear_dalton_config_caches()


def test_drive_routes_return_404_before_auth_permission_and_param_checks_when_off(
    monkeypatch,
):
    """Both Drive routers return 404 before auth, permission, or query/body validation when off."""
    cfg = InfrastructureConfig(features={"drive": FeatureFlagOverride(enabled=False)})
    monkeypatch.setattr(feature_catalog, "get_infrastructure_config", lambda: cfg)

    app = FastAPI()
    app.include_router(drive_app.router)
    app.include_router(drive_mount_app.router)

    # Valid service credential emptying trash would return 403 if the kill switch ran late.
    service_principal = Principal(OWNER, "service", scopes=("drive:read", "drive:write"))
    app.dependency_overrides[get_principal] = lambda: service_principal
    # Valid mount identity with missing required `space` query param would return 422 if late.
    identity = LivefsIdentity(computer_id=COMPUTER, user_id=OWNER, root_dir=ROOT)
    app.dependency_overrides[drive_mount_app._caller] = lambda: identity

    client = TestClient(app)

    trash_resp = client.delete("/api/v1/drive/personal/trash")
    assert trash_resp.status_code == 404
    assert trash_resp.json()["detail"]["type"] == "not_found"

    bad_json_resp = client.post(
        "/api/v1/drive/personal/folders",
        content=b"{bad",
        headers={"Content-Type": "application/json"},
    )
    assert bad_json_resp.status_code == 404
    assert bad_json_resp.json()["detail"]["type"] == "not_found"

    manifest_resp = client.get("/api/v1/livefs/drive/manifest")
    assert manifest_resp.status_code == 404
    assert manifest_resp.json()["code"] == "not_found"

    # Without any auth overrides (unauthenticated requests), both routers still return 404.
    app.dependency_overrides.clear()
    assert client.delete("/api/v1/drive/personal/trash").status_code == 404
    assert client.get("/api/v1/livefs/drive/manifest").status_code == 404


def _load_minio_init_module():
    spec = importlib.util.spec_from_file_location(
        "minio_init_drive_guard_test", REPO_ROOT / "scripts/standalone/minio_init.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_stateful_minio_s3(s3_spec):
    fake = create_autospec(s3_spec)
    ver_state = {}
    lc_state = {}

    def _get_lc(*, Bucket, **_kw):
        if Bucket not in lc_state:
            raise ClientError(
                {"Error": {"Code": "NoSuchLifecycleConfiguration", "Message": "none"}},
                "GetBucketLifecycleConfiguration",
            )
        return {"Rules": list(lc_state[Bucket])}

    fake.get_bucket_policy.side_effect = ClientError(
        {"Error": {"Code": "NoSuchBucketPolicy", "Message": "none"}},
        "GetBucketPolicy",
    )
    fake.delete_bucket_policy.side_effect = ClientError(
        {"Error": {"Code": "NoSuchBucketPolicy", "Message": "none"}},
        "DeleteBucketPolicy",
    )
    fake.get_bucket_versioning.side_effect = (
        lambda *, Bucket, **_kw: {"Status": ver_state[Bucket]} if Bucket in ver_state else {}
    )
    fake.put_bucket_versioning.side_effect = (
        lambda *, Bucket, VersioningConfiguration, **_kw: ver_state.__setitem__(
            Bucket, VersioningConfiguration["Status"]
        )
        or {}
    )
    fake.get_bucket_lifecycle_configuration.side_effect = _get_lc
    fake.put_bucket_lifecycle_configuration.side_effect = (
        lambda *, Bucket, LifecycleConfiguration, **_kw: lc_state.__setitem__(
            Bucket, list(LifecycleConfiguration.get("Rules", []))
        )
        or {}
    )
    return fake, ver_state, lc_state


def test_minio_init_skips_lifecycle_writes_and_keeps_policy_error_semantics(monkeypatch):
    """Standalone MinIO init applies unified secondary rules on NoSuchBucketPolicy and fails on policy errors like AccessDenied."""
    minio_init = _load_minio_init_module()

    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME", "chat-uploads")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID", "ak")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY", "sk")
    monkeypatch.delenv("STORAGE_PROVIDER", raising=False)
    monkeypatch.delenv("STORAGE_BUCKET_NAME", raising=False)
    monkeypatch.delenv("DALTON_ASR_STORAGE_BUCKET_NAME", raising=False)

    s3_spec = boto3.client(
        "s3",
        endpoint_url="http://minio:9000",
        aws_access_key_id="ak",
        aws_secret_access_key="sk",
        region_name="us-east-1",
    )

    # 1. NoSuchBucketPolicy -> exit 0, versioning Enabled, secondary lifecycle rules written.
    fake_ok, ver_state, lc_state = _make_stateful_minio_s3(s3_spec)
    monkeypatch.setattr(
        minio_init.boto3,
        "client",
        create_autospec(boto3.session.Session().client, return_value=fake_ok),
    )
    assert minio_init.main() == 0
    assert ver_state["chat-uploads"] == "Enabled"
    assert {r["ID"] for r in lc_state["chat-uploads"]} == {
        "dalton-transcription-audio-expire",
        "dalton-noncurrent-expire",
        "dalton-expired-delete-marker",
    }

    # 2. Other policy errors (e.g., AccessDenied) still fail with exit 1 before writing lifecycle.
    fake_fail = create_autospec(s3_spec)
    fake_fail.delete_bucket_policy.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "denied"}},
        "DeleteBucketPolicy",
    )
    monkeypatch.setattr(
        minio_init.boto3,
        "client",
        create_autospec(boto3.session.Session().client, return_value=fake_fail),
    )
    assert minio_init.main() == 1
    fake_fail.put_bucket_lifecycle_configuration.assert_not_called()


def test_minio_init_dedups_asr_bucket_by_endpoint_and_bucket_name(monkeypatch):
    """External main bucket is skipped while built-in ASR bucket is initialized; main/aux same bucket name is rejected."""
    minio_init = _load_minio_init_module()

    s3_spec = boto3.client(
        "s3",
        endpoint_url="http://minio:9000",
        aws_access_key_id="ak",
        aws_secret_access_key="sk",
        region_name="us-east-1",
    )

    # Case 1: STORAGE_BUCKET_NAME is on external S3 while ASR uses a distinct bucket on local MinIO.
    fake_s3, _ver, _lc = _make_stateful_minio_s3(s3_spec)
    monkeypatch.setattr(
        minio_init.boto3,
        "client",
        create_autospec(boto3.session.Session().client, return_value=fake_s3),
    )
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME", "chat-uploads")
    monkeypatch.setenv("MINIO_ROOT_USER", "ak")
    monkeypatch.setenv("MINIO_ROOT_PASSWORD", "sk")
    monkeypatch.setenv("STORAGE_PROVIDER", "s3")
    monkeypatch.setenv("STORAGE_ENDPOINT_URL", "https://s3.external.example")
    monkeypatch.setenv("STORAGE_BUCKET_NAME", "external-main")
    monkeypatch.setenv("STORAGE_ACCESS_KEY_ID", "ext-ak")
    monkeypatch.setenv("STORAGE_SECRET_ACCESS_KEY", "ext-sk")
    monkeypatch.setenv("DALTON_ASR_STORAGE_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("DALTON_ASR_STORAGE_BUCKET_NAME", "transcriptions")

    assert minio_init.main() == 0
    cleared = [call.kwargs["Bucket"] for call in fake_s3.delete_bucket_policy.call_args_list]
    assert cleared == ["chat-uploads", "transcriptions"]

    # Case 2: Main bucket and ASR sharing the same bucket name is rejected.
    monkeypatch.setenv("STORAGE_BUCKET_NAME", "transcriptions")
    assert minio_init.main() == 1

    # Case 3: ASR sharing chat-uploads on built-in MinIO with same prefix initializes once.
    fake_s3_same, _ver2, _lc2 = _make_stateful_minio_s3(s3_spec)
    monkeypatch.setattr(
        minio_init.boto3,
        "client",
        create_autospec(boto3.session.Session().client, return_value=fake_s3_same),
    )
    monkeypatch.setenv("STORAGE_BUCKET_NAME", "external-main")
    monkeypatch.setenv("DALTON_ASR_STORAGE_BUCKET_NAME", "chat-uploads")
    monkeypatch.delenv("DALTON_ASR_STORAGE_KEY_PREFIX", raising=False)
    assert minio_init.main() == 0
    cleared_same = [
        call.kwargs["Bucket"] for call in fake_s3_same.delete_bucket_policy.call_args_list
    ]
    assert cleared_same == ["chat-uploads"]


def test_langalpha_doc_drive_restores_upstream_and_adds_dalton_overlay_note():
    """Upstream references/drive.md drops the Dalton admin-enablement block,
    and content_assembly.py injects only the concise no-mount + history note."""
    from src.dalton import content_assembly

    source = LANGALPHA_DOC_DRIVE.read_text(encoding="utf-8")
    assert "config.dalton.yaml" not in source
    assert "config.core.yaml" not in source
    assert "You have the Drive when your prompt has a `<drive_system>` section." in source

    assembled = content_assembly.read_assembled_text(LANGALPHA_DOC_DRIVE)
    assert "## What it is" in assembled
    assert "no computer mounts the Drive" in assembled
    assert "30 days" in assembled
    assert "up to 10 for 30 days" in assembled
    assert "config.dalton.yaml" not in assembled


def test_multipart_cleanup_warning_says_what_to_set_on_minio():
    """MinIO's lifecycle API serves no ``AbortIncompleteMultipartUpload`` rule, so
    against it the rule check is ``False`` at every startup and the warning is all
    an operator gets: it has to name MinIO's own setting beside the S3 and R2 rule."""
    tree = ast.parse(LIFESPAN_PY_PATH.read_text(encoding="utf-8"))
    messages = [
        node.args[0].value
        for node in ast.walk(tree)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "warning"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and "Storage bucket has no rule expiring incomplete multipart uploads" in node.args[0].value
        )
    ]
    assert len(messages) == 1, messages
    message = messages[0]

    assert "AbortIncompleteMultipartUpload" in message
    assert "stale_uploads_expiry" in message
    assert "MINIO_API_STALE_UPLOADS_EXPIRY" in message
    assert "168h" in message


@pytest.mark.parametrize(
    ("browser_endpoint", "browser_uploads", "signed", "computer_direct", "browser_direct"),
    [
        ("", False, False, False, False),
        ("", True, False, False, False),
        ("https://files.example.com", False, True, True, False),
        ("https://files.example.com", True, True, True, True),
    ],
)
@pytest.mark.asyncio
async def test_store_address_is_handed_out_only_when_reachable(
    monkeypatch, browser_endpoint, browser_uploads, signed, computer_direct, browser_direct
):
    """An internal store (``http://minio:9000``) is reached through this API, by ``la`` too."""
    from src.dalton import drive_support

    monkeypatch.setenv("STORAGE_BROWSER_ENDPOINT_URL", browser_endpoint)
    monkeypatch.setattr(
        drive_support,
        "browser_uploads_enabled",
        create_autospec(drive_support.browser_uploads_enabled, return_value=browser_uploads),
    )
    entry = SimpleNamespace(entry_id="e1", head_seq=2, name="s.bin")
    found = SimpleNamespace(size=5, sha256="a" * 64)
    service = drive_app.drive
    monkeypatch.setattr(service, "open", create_autospec(service.open, return_value=SimpleNamespace()))
    monkeypatch.setattr(service, "content", create_autospec(service.content, return_value=(entry, found)))
    monkeypatch.setattr(
        service, "signed_url", create_autospec(service.signed_url, return_value="https://files.example.com/x")
    )
    begin = create_autospec(drive_app.uploads.begin, return_value={"mode": "relay"})
    monkeypatch.setattr(drive_app.uploads, "begin", begin)
    monkeypatch.setattr(drive_app, "actor", create_autospec(drive_app.actor, return_value=None))
    computer = SimpleNamespace(user_id="u1", auth="computer")

    link = await drive_app.content_link("personal", computer, path="s.bin", id=None, seq=None)
    assert link["signed"] is signed
    if not signed:
        assert link["url"].startswith("/api/v1/drive/personal/content?id=e1&seq=2")

    browser = SimpleNamespace(user_id="u1", auth="session")
    for principal, direct in ((computer, computer_direct), (browser, browser_direct)):
        await drive_app.begin_upload("personal", SimpleNamespace(), SimpleNamespace(), principal)
        assert begin.await_args.kwargs["direct"] is direct
