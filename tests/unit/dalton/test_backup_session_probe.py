"""Unit tests for post-failure backup session probing.

Verifies that when mirroring projects on a computer or sweeping changed projects
fails, a single direct ``runtime.refresh_state()`` probe under a short timeout
stops remaining workspaces on failure/timeout/missing runtime while preserving
existing continuation, strict ``BackupIncomplete``, and sweep fallback semantics
when the probe succeeds.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from unittest.mock import create_autospec, patch

import aiodocker
import aiohttp
import pytest
from aiodocker.containers import DockerContainer

from harness.config.agent import AgentConfig
from harness.config.core import (
    CoreConfig,
    DockerConfig,
    FilesystemConfig,
    LoggingConfig,
    MCPConfig,
    SandboxConfig,
    SecurityConfig,
)
from harness.core.sandbox.providers.docker import DockerRuntime
from harness.core.sandbox.runtime import RuntimeState, SandboxRuntime
from harness.core.sandbox.sandbox import Sandbox
from harness.core.session import Session
from src.dalton.services import backup_session_probe, stop_backup
from src.dalton.services.backup_session_probe import (
    backup_probe_target,
    probe_backup_session_alive,
    stop_remaining_backups,
)
from src.server.ports.workspace_layout import layout_from_binding
from src.server.services.computer_manager import (
    ComputerBinding,
    ComputerManager,
    _machine_backup,
    _provisioning,
)
from src.server.services.computer_manager._machine_backup import MachineBackupMixin
from src.server.services.computer_manager._provisioning import ProvisioningMixin
from src.server.services.computer_manager._sessions import SessionCacheMixin
from src.server.services.persistence.sync_result import (
    BackupIncomplete,
    SyncResult,
    UnsavedFile,
)
from src.server.services.persistence.transfer import SweepResult

COMPUTER_ID = "comp-probe"
SANDBOX_ID = "sb-probe"
ROOT = "/home/workspace"


def _make_session_with_runtime(
    *,
    sandbox_id: str = SANDBOX_ID,
    refresh_state_side_effect=None,
    refresh_state_return=RuntimeState.RUNNING,
    runtime: SandboxRuntime | None = None,
    with_runtime: bool = True,
) -> tuple[Session, SandboxRuntime | None]:
    rt: SandboxRuntime | None = None
    if with_runtime:
        if runtime is not None:
            rt = runtime
        else:
            rt = create_autospec(SandboxRuntime, instance=True)
            rt.id = sandbox_id
            rt.working_dir = ROOT
            if refresh_state_side_effect is not None:
                rt.refresh_state.side_effect = refresh_state_side_effect
            else:
                rt.refresh_state.return_value = refresh_state_return

    sandbox = create_autospec(Sandbox, instance=True)
    sandbox.sandbox_id = sandbox_id
    sandbox.runtime = rt
    sandbox.ensure_sandbox_ready.return_value = None

    session = create_autospec(Session, instance=True)
    session.sandbox = sandbox
    return session, rt


def _make_agent_config() -> AgentConfig:
    core = CoreConfig(
        sandbox=SandboxConfig(provider="docker", docker=DockerConfig()),
        filesystem=FilesystemConfig(
            working_directory=ROOT,
            allowed_directories=[ROOT, "/tmp"],
        ),
        security=SecurityConfig(),
        logging=LoggingConfig(),
        mcp=MCPConfig(servers=[]),
    )
    cfg = create_autospec(AgentConfig, instance=True)
    cfg.sandbox = core.sandbox
    cfg.filesystem = core.filesystem
    cfg.to_core_config.side_effect = lambda: core.model_copy(deep=True)
    return cfg


class _BackupHarness(MachineBackupMixin, ProvisioningMixin):
    _session_sandbox_id = staticmethod(SessionCacheMixin._session_sandbox_id)

    def __init__(self, cached_session: Session | None = None) -> None:
        self._cached = cached_session
        self.config = _make_agent_config()

    def _cached_session(self, computer_id: str) -> Session | None:
        return self._cached

    @asynccontextmanager
    async def _held_workspace_folder(self, workspace_id: str):
        yield f"dir-{workspace_id}"

    async def _project_layout(
        self,
        workspace_id: str,
        computer_id: str,
        *,
        dir_name: str | None = None,
        root: str | None = None,
    ):
        return layout_from_binding(
            workspace_id,
            {"dir_name": dir_name, "computer_id": computer_id},
            root=root or ROOT,
        )


def _make_binding(workspace_id: str = "") -> ComputerBinding:
    return ComputerBinding(
        workspace_id=workspace_id,
        computer_id=COMPUTER_ID,
        kind="docker",
        root_dir=ROOT,
        provider_ref=SANDBOX_ID,
        files_backup=True,
    )


@pytest.mark.asyncio
async def test_all_five_succeed_zero_refresh_state_calls() -> None:
    """Case 1: when all 5 projects succeed, refresh_state is never called."""
    session, runtime = _make_session_with_runtime()
    harness = _BackupHarness(cached_session=session)
    backup_spy = create_autospec(
        ProvisioningMixin.backup_project_files, return_value=True
    )
    harness.backup_project_files = backup_spy.__get__(harness, _BackupHarness)

    ordered = [f"ws-{i}" for i in range(5)]
    mirrored = await harness._mirror_projects(
        COMPUTER_ID,
        ordered,
        expected_sandbox_id=SANDBOX_ID,
        session=session,
    )

    assert mirrored == 5
    assert backup_spy.await_count == 5
    assert runtime is not None
    runtime.refresh_state.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["return_false", "raise_error"])
async def test_second_fails_and_probe_raises_stops_remaining_non_strict(
    failure_mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Case 2: item 2 fails (False or exception) and refresh_state raises;
    only items 1-2 run, items 3-5 have zero calls and zero state writes,
    and non-strict returns mirrored count 1."""
    session, runtime = _make_session_with_runtime(
        refresh_state_side_effect=RuntimeError("Session is closed")
    )
    harness = _BackupHarness(cached_session=session)
    ordered = [f"ws-{i}" for i in range(5)]

    attempted: list[str] = []
    status_writes: list[str] = []

    async def fake_backup(
        self,
        workspace_id: str,
        *,
        computer_id: str | None = None,
        strict: bool = False,
        expected_sandbox_id: str | None = None,
        session: Session | None = None,
        layout=None,
        held_folder: str | None = None,
        routine: bool = False,
    ) -> bool:
        attempted.append(workspace_id)
        if workspace_id == "ws-1":
            status_writes.append(workspace_id)
            if failure_mode == "raise_error":
                raise RuntimeError("upload failed")
            return False
        return True

    backup_spy = create_autospec(
        ProvisioningMixin.backup_project_files, side_effect=fake_backup
    )
    harness.backup_project_files = backup_spy.__get__(harness, _BackupHarness)

    with caplog.at_level(logging.WARNING, logger=backup_session_probe.__name__):
        mirrored = await harness._mirror_projects(
            COMPUTER_ID,
            ordered,
            expected_sandbox_id=SANDBOX_ID,
            strict=False,
            session=None,
            routine=True,
        )

    assert mirrored == 1
    assert attempted == ["ws-0", "ws-1"]
    assert status_writes == ["ws-1"]
    assert runtime is not None
    runtime.refresh_state.assert_awaited_once()
    probe_warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == backup_session_probe.__name__ and r.levelno == logging.WARNING
    ]
    assert len(probe_warnings) == 1
    assert COMPUTER_ID in probe_warnings[0]
    assert "RuntimeError: Session is closed" in probe_warnings[0]
    assert "skipping remaining 3 workspace(s)" in probe_warnings[0]


@pytest.mark.asyncio
async def test_runtime_swap_on_same_session_still_probes_original_runtime() -> None:
    """Same session swaps session.sandbox.runtime mid-failure (old raises, new
    succeeds): _mirror_projects probes the original runtime captured before the
    backup and stops."""
    session, old_runtime = _make_session_with_runtime(
        refresh_state_side_effect=RuntimeError("Session is closed")
    )
    new_runtime = create_autospec(SandboxRuntime, instance=True)
    new_runtime.id = SANDBOX_ID
    new_runtime.working_dir = ROOT
    new_runtime.refresh_state.return_value = RuntimeState.RUNNING

    harness = _BackupHarness(cached_session=session)
    attempted: list[str] = []

    async def fake_backup(
        self,
        workspace_id: str,
        *,
        computer_id: str | None = None,
        strict: bool = False,
        expected_sandbox_id: str | None = None,
        session: Session | None = None,
        layout=None,
        held_folder: str | None = None,
        routine: bool = False,
    ) -> bool:
        attempted.append(workspace_id)
        if workspace_id == "ws-1":
            # Same session installs a new healthy runtime during a failed reconnect.
            assert session is not None and session.sandbox is not None
            session.sandbox.runtime = new_runtime
            return False
        return True

    backup_spy = create_autospec(
        ProvisioningMixin.backup_project_files, side_effect=fake_backup
    )
    harness.backup_project_files = backup_spy.__get__(harness, _BackupHarness)

    mirrored = await harness._mirror_projects(
        COMPUTER_ID,
        ["ws-0", "ws-1", "ws-2", "ws-3"],
        expected_sandbox_id=SANDBOX_ID,
        strict=False,
        session=session,
    )

    assert mirrored == 1
    assert attempted == ["ws-0", "ws-1"]
    assert old_runtime is not None
    old_runtime.refresh_state.assert_awaited_once()
    new_runtime.refresh_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_mirror_uses_same_resolved_session_for_backup_and_probe() -> None:
    """When session=None (cached routine stop path), the session resolved before
    backup_project_files is passed to both backup and probe even if the cache
    rotates mid-call."""
    closed_session, closed_runtime = _make_session_with_runtime(
        refresh_state_side_effect=RuntimeError("Session is closed")
    )
    fresh_session, fresh_runtime = _make_session_with_runtime(
        refresh_state_return=RuntimeState.RUNNING
    )
    harness = _BackupHarness(cached_session=closed_session)

    seen_sessions: list[Session | None] = []

    async def fake_sync_to_db(workspace_id: str, sandbox: Sandbox, *, layout, routine: bool = False, last_copy: bool = False, whole_history: bool = False):
        seen_sessions.append(harness._cached)
        if workspace_id == "ws-1":
            # Cache swaps to a different healthy session while ws-1 is failing.
            harness._cached = fresh_session
            raise RuntimeError("Session is closed")
        return SyncResult(synced=1)

    with patch.object(
        _provisioning.FilePersistenceService,
        "sync_to_db",
        autospec=True,
        side_effect=fake_sync_to_db,
    ) as sync_spy:
        mirrored = await harness._mirror_projects(
            COMPUTER_ID,
            ["ws-0", "ws-1", "ws-2", "ws-3"],
            expected_sandbox_id=SANDBOX_ID,
            strict=False,
            session=None,
            routine=True,
        )

    assert mirrored == 1
    assert [c.args[0] for c in sync_spy.await_args_list] == ["ws-0", "ws-1"]
    assert closed_runtime is not None
    assert fresh_runtime is not None
    closed_runtime.refresh_state.assert_awaited_once()
    fresh_runtime.refresh_state.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("total", "expected_unmirrored", "failure_exc"),
    [
        (4, 3, RuntimeError("Session is closed")),
        (
            5,
            4,
            BackupIncomplete(
                "unsaved file", [UnsavedFile(path="a.txt", reason="failed")]
            ),
        ),
    ],
)
async def test_strict_mode_counts_failed_plus_remaining_and_clears_unsaved(
    total: int, expected_unmirrored: int, failure_exc: Exception
) -> None:
    """Case 3: strict=True raises BackupIncomplete with unmirrored count equal
    to failed item + skipped remaining items, and empty unsaved list."""
    session, runtime = _make_session_with_runtime(
        refresh_state_side_effect=RuntimeError("Session is closed")
    )
    harness = _BackupHarness(cached_session=session)
    ordered = [f"ws-{i}" for i in range(total)]
    attempted: list[str] = []

    async def fake_backup(
        self,
        workspace_id: str,
        *,
        computer_id: str | None = None,
        strict: bool = False,
        expected_sandbox_id: str | None = None,
        session: Session | None = None,
        layout=None,
        held_folder: str | None = None,
        routine: bool = False,
    ) -> bool:
        attempted.append(workspace_id)
        if workspace_id == "ws-1":
            raise failure_exc
        return True

    backup_spy = create_autospec(
        ProvisioningMixin.backup_project_files, side_effect=fake_backup
    )
    harness.backup_project_files = backup_spy.__get__(harness, _BackupHarness)

    with pytest.raises(BackupIncomplete) as exc_info:
        await harness._mirror_projects(
            COMPUTER_ID,
            ordered,
            expected_sandbox_id=SANDBOX_ID,
            strict=True,
            session=session,
        )

    assert attempted == ["ws-0", "ws-1"]
    assert f"{expected_unmirrored} of {total}" in str(exc_info.value)
    assert exc_info.value.unsaved == []
    assert runtime is not None
    runtime.refresh_state.assert_awaited_once()


@pytest.mark.asyncio
async def test_strict_mode_return_false_only_appends_skipped_remaining() -> None:
    """Upstream strict mode does not append return-False items to failures;
    stopping after a return-False failure only appends the skipped remaining
    workspaces."""
    session, runtime = _make_session_with_runtime(
        refresh_state_side_effect=RuntimeError("Session is closed")
    )
    harness = _BackupHarness(cached_session=session)
    attempted: list[str] = []

    async def fake_backup(
        self,
        workspace_id: str,
        *,
        computer_id: str | None = None,
        strict: bool = False,
        expected_sandbox_id: str | None = None,
        session: Session | None = None,
        layout=None,
        held_folder: str | None = None,
        routine: bool = False,
    ) -> bool:
        attempted.append(workspace_id)
        return workspace_id != "ws-1"

    backup_spy = create_autospec(
        ProvisioningMixin.backup_project_files, side_effect=fake_backup
    )
    harness.backup_project_files = backup_spy.__get__(harness, _BackupHarness)

    with pytest.raises(BackupIncomplete) as exc_info:
        await harness._mirror_projects(
            COMPUTER_ID,
            ["ws-0", "ws-1", "ws-2", "ws-3"],
            expected_sandbox_id=SANDBOX_ID,
            strict=True,
            session=session,
        )

    assert attempted == ["ws-0", "ws-1"]
    assert "2 of 4" in str(exc_info.value)
    assert "ws-1" not in str(exc_info.value)
    assert "ws-2: skipped" in str(exc_info.value)
    assert "ws-3: skipped" in str(exc_info.value)
    assert exc_info.value.unsaved == []
    assert runtime is not None
    runtime.refresh_state.assert_awaited_once()


@pytest.mark.asyncio
async def test_single_failure_with_healthy_probe_continues_remaining() -> None:
    """Case 4: when item 2 fails but refresh_state succeeds, remaining items run."""
    session, runtime = _make_session_with_runtime(
        refresh_state_return=RuntimeState.RUNNING
    )
    harness = _BackupHarness(cached_session=session)
    ordered = [f"ws-{i}" for i in range(5)]
    attempted: list[str] = []

    async def fake_backup(
        self,
        workspace_id: str,
        *,
        computer_id: str | None = None,
        strict: bool = False,
        expected_sandbox_id: str | None = None,
        session: Session | None = None,
        layout=None,
        held_folder: str | None = None,
        routine: bool = False,
    ) -> bool:
        attempted.append(workspace_id)
        return workspace_id != "ws-1"

    backup_spy = create_autospec(
        ProvisioningMixin.backup_project_files, side_effect=fake_backup
    )
    harness.backup_project_files = backup_spy.__get__(harness, _BackupHarness)

    mirrored = await harness._mirror_projects(
        COMPUTER_ID,
        ordered,
        expected_sandbox_id=SANDBOX_ID,
        strict=False,
        session=session,
    )

    assert mirrored == 4
    assert attempted == ordered
    assert runtime is not None
    runtime.refresh_state.assert_awaited_once()


@pytest.mark.asyncio
async def test_probe_timeout_probes_once_and_stops(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Case 5: when refresh_state times out, it is called once and treated as stop."""

    async def slow_refresh_state() -> RuntimeState:
        await asyncio.sleep(5.0)
        return RuntimeState.RUNNING

    session, runtime = _make_session_with_runtime(
        refresh_state_side_effect=slow_refresh_state
    )
    harness = _BackupHarness(cached_session=session)
    attempted: list[str] = []

    async def fake_backup(
        self,
        workspace_id: str,
        *,
        computer_id: str | None = None,
        strict: bool = False,
        expected_sandbox_id: str | None = None,
        session: Session | None = None,
        layout=None,
        held_folder: str | None = None,
        routine: bool = False,
    ) -> bool:
        attempted.append(workspace_id)
        return workspace_id != "ws-1"

    backup_spy = create_autospec(
        ProvisioningMixin.backup_project_files, side_effect=fake_backup
    )
    harness.backup_project_files = backup_spy.__get__(harness, _BackupHarness)

    monkeypatch.setattr(backup_session_probe, "BACKUP_SESSION_PROBE_TIMEOUT_S", 0.05)

    with caplog.at_level(logging.WARNING, logger=backup_session_probe.__name__):
        mirrored = await harness._mirror_projects(
            COMPUTER_ID,
            ["ws-0", "ws-1", "ws-2", "ws-3", "ws-4"],
            expected_sandbox_id=SANDBOX_ID,
            strict=False,
            session=session,
        )

    assert mirrored == 1
    assert attempted == ["ws-0", "ws-1"]
    assert runtime is not None
    runtime.refresh_state.assert_awaited_once()
    probe_warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == backup_session_probe.__name__ and r.levelno == logging.WARNING
    ]
    assert len(probe_warnings) == 1
    assert "timed out after 0.05s" in probe_warnings[0]
    assert "skipping remaining 3 workspace(s)" in probe_warnings[0]


@pytest.mark.asyncio
async def test_sweep_failure_probe_dead_skips_enumeration_and_raises_backup_incomplete() -> None:
    """Case 6a: sweep raises and probe fails -> get_live_workspace_ids_for_computer
    is never called, _backup_changes returns False, and backup_computer_changes
    raises BackupIncomplete."""
    session, runtime = _make_session_with_runtime(
        refresh_state_side_effect=RuntimeError("Session is closed")
    )
    ComputerManager.reset_instance()
    try:
        manager = ComputerManager(_make_agent_config())
        binding = _make_binding(workspace_id="")
        manager._binding_from_computer = create_autospec(
            manager._binding_from_computer, return_value=binding
        )
        manager.cached_session_for_computer = create_autospec(
            manager.cached_session_for_computer, return_value=session
        )
        manager._changed_projects = create_autospec(
            manager._changed_projects,
            side_effect=RuntimeError("sweep exec failed"),
        )
        manager.backup_project_files = create_autospec(
            manager.backup_project_files, return_value=True
        )

        computer_row = {
            "computer_id": COMPUTER_ID,
            "provider_ref": SANDBOX_ID,
            "status": "running",
        }

        with (
            patch(
                "src.server.database.computer.get_computer",
                autospec=True,
                return_value=computer_row,
            ),
            patch.object(
                _machine_backup,
                "get_live_workspace_ids_for_computer",
                autospec=True,
                return_value=["ws-0", "ws-1"],
            ) as list_ws,
        ):
            assert await manager._backup_changes(binding, session) is False
            list_ws.assert_not_awaited()
            manager.backup_project_files.assert_not_awaited()

            with pytest.raises(BackupIncomplete):
                await manager.backup_computer_changes(COMPUTER_ID)

            list_ws.assert_not_awaited()
            manager.backup_project_files.assert_not_awaited()

        assert runtime is not None
        assert runtime.refresh_state.await_count == 2
    finally:
        ComputerManager.reset_instance()


@pytest.mark.asyncio
async def test_sweep_failure_probe_alive_keeps_fallback() -> None:
    """Case 6b: sweep raises but probe succeeds -> falls back to enumerating
    and mirroring all workspaces on the computer."""
    session, runtime = _make_session_with_runtime(
        refresh_state_return=RuntimeState.RUNNING
    )
    ComputerManager.reset_instance()
    try:
        manager = ComputerManager(_make_agent_config())
        binding = _make_binding(workspace_id="")
        manager._binding_from_computer = create_autospec(
            manager._binding_from_computer, return_value=binding
        )
        manager.cached_session_for_computer = create_autospec(
            manager.cached_session_for_computer, return_value=session
        )
        manager._changed_projects = create_autospec(
            manager._changed_projects,
            side_effect=RuntimeError("transient sweep timeout"),
        )
        manager.backup_project_files = create_autospec(
            manager.backup_project_files, return_value=True
        )

        computer_row = {
            "computer_id": COMPUTER_ID,
            "provider_ref": SANDBOX_ID,
            "status": "running",
        }

        with (
            patch(
                "src.server.database.computer.get_computer",
                autospec=True,
                return_value=computer_row,
            ),
            patch.object(
                _machine_backup,
                "get_live_workspace_ids_for_computer",
                autospec=True,
                return_value=["ws-0", "ws-1"],
            ) as list_ws,
        ):
            done = await manager.backup_computer_changes(COMPUTER_ID)

        assert done is True
        list_ws.assert_awaited_once_with(COMPUTER_ID)
        assert [c.args[0] for c in manager.backup_project_files.await_args_list] == [
            "ws-0",
            "ws-1",
        ]
        assert runtime is not None
        runtime.refresh_state.assert_awaited_once()
    finally:
        ComputerManager.reset_instance()


@pytest.mark.asyncio
async def test_sweep_runtime_swap_on_same_session_still_probes_original_runtime(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When _changed_projects swaps session.sandbox.runtime before raising,
    _backup_changes probes the runtime captured before the sweep and stops."""
    session, old_runtime = _make_session_with_runtime(
        refresh_state_side_effect=RuntimeError("Session is closed")
    )
    new_runtime = create_autospec(SandboxRuntime, instance=True)
    new_runtime.id = SANDBOX_ID
    new_runtime.working_dir = ROOT
    new_runtime.refresh_state.return_value = RuntimeState.RUNNING

    ComputerManager.reset_instance()
    try:
        manager = ComputerManager(_make_agent_config())
        binding = _make_binding(workspace_id="")

        async def swap_and_fail(_binding, active_session):
            active_session.sandbox.runtime = new_runtime
            raise RuntimeError("sweep exec failed")

        manager._changed_projects = create_autospec(
            manager._changed_projects, side_effect=swap_and_fail
        )
        manager.backup_project_files = create_autospec(
            manager.backup_project_files, return_value=True
        )

        with (
            caplog.at_level(logging.WARNING, logger=backup_session_probe.__name__),
            patch.object(
                _machine_backup,
                "get_live_workspace_ids_for_computer",
                autospec=True,
                return_value=["ws-0", "ws-1"],
            ) as list_ws,
        ):
            assert await manager._backup_changes(binding, session) is False
            list_ws.assert_not_awaited()
            manager.backup_project_files.assert_not_awaited()

        assert old_runtime is not None
        old_runtime.refresh_state.assert_awaited_once()
        new_runtime.refresh_state.assert_not_awaited()
        probe_warnings = [
            r.getMessage()
            for r in caplog.records
            if r.name == backup_session_probe.__name__ and r.levelno == logging.WARNING
        ]
        assert len(probe_warnings) == 1
        assert COMPUTER_ID in probe_warnings[0]
        assert "RuntimeError: Session is closed" in probe_warnings[0]
        assert "skipping fallback backup" in probe_warnings[0]
    finally:
        ComputerManager.reset_instance()


@pytest.mark.asyncio
async def test_sweep_runtime_attached_during_sweep_probes_current_runtime() -> None:
    """No runtime is attached when the sweep starts; one is attached before the
    sweep raises. The probe falls back to the session's current runtime, finds
    it healthy, and the normal sweep fallback runs."""
    session, _ = _make_session_with_runtime(with_runtime=False)
    attached = create_autospec(SandboxRuntime, instance=True)
    attached.id = SANDBOX_ID
    attached.working_dir = ROOT
    attached.refresh_state.return_value = RuntimeState.RUNNING

    ComputerManager.reset_instance()
    try:
        manager = ComputerManager(_make_agent_config())
        binding = _make_binding(workspace_id="")

        async def attach_and_fail(_binding, active_session):
            active_session.sandbox.runtime = attached
            raise RuntimeError("sweep exec failed")

        manager._changed_projects = create_autospec(
            manager._changed_projects, side_effect=attach_and_fail
        )
        manager.backup_project_files = create_autospec(
            manager.backup_project_files, return_value=True
        )

        with patch.object(
            _machine_backup,
            "get_live_workspace_ids_for_computer",
            autospec=True,
            return_value=["ws-0", "ws-1"],
        ) as list_ws:
            assert await manager._backup_changes(binding, session) is True
            list_ws.assert_awaited_once()

        attached.refresh_state.assert_awaited_once()
        assert manager.backup_project_files.await_count == 2
    finally:
        ComputerManager.reset_instance()


@pytest.mark.asyncio
async def test_real_aiodocker_container_with_closed_aiohttp_session_raises_on_refresh_state() -> None:
    """Case 7: a real aiodocker DockerContainer backed by a closed aiohttp
    ClientSession raises RuntimeError on DockerRuntime.refresh_state(), and
    probe_backup_session_alive returns False."""
    client_session = aiohttp.ClientSession()
    await client_session.close()
    docker_client = aiodocker.Docker(
        url="http://127.0.0.1:2375", session=client_session
    )
    container = DockerContainer(docker_client, id="fake-container-id")
    runtime = DockerRuntime(container, runtime_id="fake-container-id")

    with pytest.raises(RuntimeError):
        await runtime.refresh_state()

    session, _ = _make_session_with_runtime(runtime=runtime)
    assert await probe_backup_session_alive(session, computer_id=COMPUTER_ID) is False
    assert await probe_backup_session_alive(runtime, computer_id=COMPUTER_ID) is False


@pytest.mark.asyncio
async def test_probe_without_runtime_returns_false_and_stop_helper_logs_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Missing session/sandbox/runtime stops cleanly; stop_remaining_backups
    emits one English warning and takes the waiting workspaces out once."""
    no_runtime_session, _ = _make_session_with_runtime(with_runtime=False)
    no_sandbox_session = create_autospec(Session, instance=True)
    no_sandbox_session.sandbox = None

    assert backup_probe_target(None) is None
    assert backup_probe_target(no_sandbox_session) is None
    assert backup_probe_target(no_runtime_session) is None
    assert await probe_backup_session_alive(None, computer_id=COMPUTER_ID) is False
    assert (
        await probe_backup_session_alive(no_sandbox_session, computer_id=COMPUTER_ID)
        is False
    )
    assert (
        await probe_backup_session_alive(no_runtime_session, computer_id=COMPUTER_ID)
        is False
    )

    caplog.clear()
    waiting = ["ws-2", "ws-3"]
    with caplog.at_level(logging.WARNING, logger=backup_session_probe.__name__):
        skipped = await stop_remaining_backups(None, COMPUTER_ID, waiting)
        assert await stop_remaining_backups(None, COMPUTER_ID, waiting) == []
    assert skipped == ["ws-2", "ws-3"]
    assert waiting == []
    probe_warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == backup_session_probe.__name__ and r.levelno == logging.WARNING
    ]
    assert len(probe_warnings) == 1
    assert COMPUTER_ID in probe_warnings[0]
    assert "no runtime attached" in probe_warnings[0]
    assert "skipping remaining 2 workspace(s)" in probe_warnings[0]


@pytest.mark.asyncio
async def test_side_by_side_failures_skip_only_workspaces_not_started() -> None:
    """Four run at once and two fail on a dead runtime: the two already running
    finish and count, each waiting workspace is skipped and named once."""
    probed = asyncio.Event()

    def dead_probe(*_args, **_kwargs):
        probed.set()
        raise RuntimeError("Session is closed")

    session, _ = _make_session_with_runtime(refresh_state_side_effect=dead_probe)
    harness = _BackupHarness(cached_session=session)
    attempted: list[str] = []

    async def fake_backup(self, workspace_id: str, **_kwargs) -> bool:
        attempted.append(workspace_id)
        await asyncio.sleep(0)
        if workspace_id in ("ws-0", "ws-1"):
            raise RuntimeError("upload failed")
        await probed.wait()
        return True

    backup_spy = create_autospec(
        ProvisioningMixin.backup_project_files, side_effect=fake_backup
    )
    harness.backup_project_files = backup_spy.__get__(harness, _BackupHarness)

    with (
        patch.object(_machine_backup, "folders_at_once", autospec=True, return_value=4),
        pytest.raises(BackupIncomplete) as exc_info,
    ):
        # Only reached when the probe never runs, so a lost probe fails fast.
        async with asyncio.timeout(5):
            await harness._mirror_projects(
                COMPUTER_ID,
                [f"ws-{i}" for i in range(7)],
                expected_sandbox_id=SANDBOX_ID,
                strict=True,
                session=session,
            )

    assert attempted == ["ws-0", "ws-1", "ws-2", "ws-3"]
    message = str(exc_info.value)
    assert "5 of 7" in message
    for ws_id in ("ws-4", "ws-5", "ws-6"):
        assert message.count(f"{ws_id}: skipped") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("times_out", [False, True])
async def test_sessionless_stop_mirrors_only_changed_and_counts_the_rest_as_saved(
    monkeypatch: pytest.MonkeyPatch, times_out: bool
) -> None:
    """The temporary session is swept and used for the backup: of four
    workspaces two changed and one of those is not saved, because its backup
    fails or the stop's time runs out during it."""
    temp_session, _ = _make_session_with_runtime()
    harness = _BackupHarness(cached_session=None)
    unchanged = ["ws-2", "ws-3"]
    sweep = SweepResult(
        changed=["ws-0", "ws-1"], unchanged=unchanged, missing=[], visited=4, walk_ms=1
    )
    harness._changed_projects = create_autospec(
        harness._changed_projects, return_value=(["ws-0", "ws-1"], {}, sweep)
    )
    deadline = asyncio.timeout(None)

    async def fake_backup(workspace_id: str, **_kwargs) -> bool:
        if workspace_id == "ws-0":
            return True
        if times_out:
            deadline.reschedule(asyncio.get_running_loop().time())
            await asyncio.Event().wait()
        return False

    harness.backup_project_files = create_autospec(
        harness.backup_project_files, side_effect=fake_backup
    )

    @asynccontextmanager
    async def attach(*_args, **_kwargs):
        yield temp_session

    monkeypatch.setattr(
        stop_backup,
        "attach_stop_backup_session",
        create_autospec(stop_backup.attach_stop_backup_session, side_effect=attach),
    )
    monkeypatch.setattr(
        stop_backup.asyncio,
        "timeout_at",
        create_autospec(asyncio.timeout_at, return_value=deadline),
    )
    monkeypatch.setattr(
        _machine_backup,
        "mark_unchanged_backed_up",
        create_autospec(_machine_backup.mark_unchanged_backed_up, return_value=unchanged),
    )
    monkeypatch.setattr(
        _machine_backup,
        "folders_at_once",
        create_autospec(_machine_backup.folders_at_once, return_value=1),
    )

    outcome = await stop_backup.run_stop_backup(
        harness, _make_binding("ws-0"), workspace_id="ws-0", durable_sandbox_id=SANDBOX_ID
    )

    assert harness._changed_projects.await_args.args[1] is temp_session
    calls = harness.backup_project_files.await_args_list
    assert [call.args[0] for call in calls] == ["ws-0", "ws-1"]
    assert all(call.kwargs["session"] is temp_session for call in calls)
    assert outcome.timed_out is times_out
    assert (outcome.mirrored, outcome.total, outcome.skipped) == (3, 4, 1)
