"""Regression guards for sync44 group d (computers, sandbox, wsfiles, config)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import socket
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec, patch

import pytest

from harness.config.file_utils import load_yaml_config
from harness.config.utils import create_sandbox_config
from harness.core.sandbox import wsfiles_transfer_runtime as wsfiles
from harness.core.sandbox.supervisor_runtime import daemon as sup_daemon
from harness.core.sandbox.supervisor_runtime import protocol as sup_proto
from src.server.database import workspace_move as ws_move_db
from src.server.services.computer_manager import _computer_move as cm_move
from src.server.services.computer_manager import _move as ws_move_svc
from src.server.services.workspace_manager import WorkspaceManager

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_merged_agent_config_pins_balanced_idle_stop_to_3000s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dalton overlay pins the default (balanced) idle_stop profile to 3000s."""
    monkeypatch.setenv("APP_ENV", "dalton")
    merged = load_yaml_config(REPO_ROOT / "agent_config.yaml")
    sandbox_cfg = create_sandbox_config(merged, autodetect=False)
    balanced = sandbox_cfg.idle_stop.balanced
    assert (balanced.unattended, balanced.warm, balanced.inactive) == (3000, 3000, 3000)
    assert sandbox_cfg.idle_stop.profile(None) == balanced


@pytest.mark.asyncio
async def test_workspace_manager_start_cleanup_registers_reap_stopped_archiving_computers() -> None:
    """start_cleanup_task must register reap_stopped_archiving_computers in _sweep_loop."""
    manager = WorkspaceManager.__new__(WorkspaceManager)
    manager._cleanup_task = None
    manager._shutdown = False
    manager.cleanup_interval = 60

    registered: list[tuple[str, float, tuple[Any, ...]]] = []

    async def _fake_sweep_loop(label: str, interval: float, *fns: Any) -> None:
        registered.append((label, interval, fns))

    manager._sweep_loop = create_autospec(manager._sweep_loop, side_effect=_fake_sweep_loop)
    manager.sweep_usage = create_autospec(manager.sweep_usage, return_value=None)

    await manager.start_cleanup_task()
    await asyncio.sleep(0)

    # Cancel background tasks created by start_cleanup_task.
    for attr in (
        "_cleanup_task",
        "_idle_task",
        "_left_folders_task",
        "_usage_task",
        "_stuck_stopping_task",
        "_primary_intents_task",
        "_paused_memory_task",
        "_kind_moves_task",
    ):
        task = getattr(manager, attr, None)
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    stuck_stop_entries = [fns for label, _interval, fns in registered if label == "stuck-stop sweep"]
    assert len(stuck_stop_entries) == 1
    assert manager.reap_stopped_archiving_computers in stuck_stop_entries[0]


def test_wsfiles_pull_file_forwards_headers_through_download_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_pull_file passes item headers into _download_verified and down to _download_to_temp."""
    payload = b"hello relay"
    digest = hashlib.sha256(payload).hexdigest()
    expected_headers = {"X-Dalton-Relay-Token": "tok-1"}
    seen_headers: list[dict[str, str] | None] = []

    def _fake_download_to_temp(
        url: str,
        folder: str,
        timeout_s: float,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[str, str, int, int]:
        seen_headers.append(headers)
        tmp_file = Path(folder) / "tmp.part"
        tmp_file.write_bytes(payload)
        return str(tmp_file), digest, len(payload), 200

    monkeypatch.setattr(wsfiles, "_download_to_temp", _fake_download_to_temp)

    (tmp_path / "notes").mkdir()
    item = {
        "path": "notes/a.txt",
        "url": "http://relay.invalid/download",
        "sha256": digest,
        "size": len(payload),
        "headers": expected_headers,
    }
    res = wsfiles._pull_file(str(tmp_path), item, 10.0, wsfiles._ByteBudget(1024 * 1024))
    assert res["status"] == "ok"
    assert seen_headers == [expected_headers]
    assert (tmp_path / "notes" / "a.txt").read_bytes() == payload


def test_daemon_caller_request_rejected_at_concurrency_limit_shape(tmp_path: Path) -> None:
    """A request carrying caller identity rejected at server concurrency limit returns server_busy."""
    started_first = threading.Event()
    release_first = threading.Event()
    called_with_callers: list[dict[str, str] | None] = []

    class _BlockingBackend(sup_daemon.ServerBackend):
        def names(self) -> set[str]:
            return {"researchdata"}

        def is_running(self, server: str) -> bool:
            return True

        def call(
            self,
            server: str,
            tool: str,
            args: dict[str, Any],
            *,
            timeout: float,
            call_id: str = "",
        ) -> dict[str, Any]:
            raise AssertionError("daemon should dispatch via call_with_caller")

        def call_with_caller(
            self,
            server: str,
            tool: str,
            args: dict[str, Any],
            timeout: float,
            caller: dict[str, str] | None = None,
            *,
            call_id: str = "",
        ) -> dict[str, Any]:
            called_with_callers.append(caller)
            started_first.set()
            release_first.wait(timeout=5.0)
            return {"content": [{"type": "text", "text": "ok"}]}

        def drop(self, server: str) -> None:
            pass

        def running(self) -> list[str]:
            return ["researchdata"]

        def call_limit(self, server: str) -> int | None:
            return 1

        def shutdown(self) -> None:
            pass

    cfg_path = tmp_path / "mcp_client_config.json"
    cfg_path.write_text(json.dumps({"servers": {"researchdata": {}}}), encoding="utf-8")

    sup = sup_daemon.Supervisor(
        str(tmp_path / "sup.sock"),
        _BlockingBackend(),
        idle_window_s=60.0,
        call_timeout_s=5.0,
        max_server_waiters=0,
        log=lambda _msg: None,
    )

    def _make_req(req_id: int, user: str) -> bytes:
        return sup_proto.encode(
            {
                "v": sup_proto.VERSION,
                "id": req_id,
                "op": sup_proto.OP_CALL,
                "server": "researchdata",
                "tool": "research",
                "args": {"q": user},
                "workspace_id": "ws-1",
                "config_path": str(cfg_path),
                "config_version": 0,
                "caller": {"user": user, "workspace": "ws-1", "thread": f"th-{req_id}"},
            }
        )

    def _read_first_frame(sock: socket.socket) -> dict[str, Any]:
        buf = b""
        while b"\n" not in buf:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf.split(b"\n", 1)[0])

    s1_srv, s1_cli = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    s2_srv, s2_cli = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    s1_cli.settimeout(5.0)
    s2_cli.settimeout(5.0)
    t1 = threading.Thread(target=sup._serve_conn, args=(s1_srv,), daemon=True)
    t1.start()
    try:
        s1_cli.sendall(_make_req(1, "alice"))
        assert started_first.wait(timeout=5.0), "first call never entered backend"

        t2 = threading.Thread(target=sup._serve_conn, args=(s2_srv,), daemon=True)
        t2.start()
        s2_cli.sendall(_make_req(2, "bob"))
        err_frame = _read_first_frame(s2_cli)
        s2_cli.close()
        t2.join(timeout=5.0)

        assert err_frame["v"] == sup_proto.VERSION
        assert err_frame["id"] == 2
        assert err_frame["type"] == "error"
        assert err_frame["code"] == "server_busy"
        assert "researchdata" in err_frame["message"]
        assert "caller" not in err_frame
    finally:
        release_first.set()
        s1_cli.close()
        s2_cli.close()
        t1.join(timeout=5.0)

    assert called_with_callers == [
        {"user": "alice", "workspace": "ws-1", "thread": "th-1"}
    ]


@pytest.mark.asyncio
async def test_whole_computer_move_to_own_computer_revokes_workspace_sharing() -> None:
    """Whole-computer move (_move_across -> _move_one -> _run_move -> commit_workspace_move) revokes sharing on brought computers."""
    move_id = "mv-ws-1"
    comp_move_id = "mv-comp-1"
    runner_id = "runner-1"
    user_id = "user-1"
    source_id = "comp-src"
    target_id = "comp-ssh"
    ws_id = "ws-1"

    executed_sql: list[tuple[str, Any]] = []

    class _FakeCursor:
        def __init__(self) -> None:
            self._rows: list[dict[str, Any]] = []

        async def __aenter__(self) -> _FakeCursor:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            executed_sql.append((sql, params))
            norm = " ".join(sql.split())
            if norm.startswith("SELECT * FROM workspace_moves WHERE move_id = %s FOR UPDATE"):
                self._rows = [
                    {
                        "move_id": move_id,
                        "user_id": user_id,
                        "workspace_id": ws_id,
                        "source_computer_id": source_id,
                        "target_computer_id": target_id,
                        "source_folder": "ws-1",
                        "phase": "staged",
                        "runner_id": runner_id,
                        "make_primary": False,
                    }
                ]
            elif "FROM computers" in norm and "takes_a_workspace" in norm:
                self._rows = [
                    {
                        "computer_id": target_id,
                        "provider_ref": "ssh-1",
                        "layout_version": 2,
                        "root_dir": "/home/dalton",
                        "kind": "ssh",
                        "takes_a_workspace": True,
                    }
                ]
            elif "FROM workspaces w" in norm and "FOR UPDATE OF w" in norm:
                self._rows = [
                    {
                        "workspace_id": ws_id,
                        "user_id": user_id,
                        "name": "Alpha",
                        "computer_id": source_id,
                        "previous_dir_names": [],
                        "previous_root_dirs": [],
                        "status": "stopped",
                        "source_root_dir": "/home/workspace",
                    }
                ]
            elif norm.startswith("UPDATE workspace_moves"):
                self._rows = [
                    {
                        "move_id": move_id,
                        "workspace_id": ws_id,
                        "source_computer_id": source_id,
                        "target_computer_id": target_id,
                        "phase": "committed",
                        "target_folder": "Alpha",
                        "runner_id": runner_id,
                    }
                ]
            else:
                self._rows = []

        async def fetchone(self) -> dict[str, Any] | None:
            return self._rows[0] if self._rows else None

        async def fetchall(self) -> list[dict[str, Any]]:
            return list(self._rows)

    class _FakeConn:
        def cursor(self, row_factory: Any = None) -> _FakeCursor:
            return _FakeCursor()

    @asynccontextmanager
    async def _fake_folder_allocation(_target: str):
        yield _FakeConn()

    manager = WorkspaceManager.__new__(WorkspaceManager)
    step_move = {
        "move_id": move_id,
        "user_id": user_id,
        "workspace_id": ws_id,
        "source_computer_id": source_id,
        "target_computer_id": target_id,
        "source_folder": "ws-1",
        "phase": "staged",
        "runner_id": runner_id,
        "make_primary": False,
    }
    comp_move = {
        "move_id": comp_move_id,
        "user_id": user_id,
        "source_computer_id": source_id,
        "target_computer_id": target_id,
        "runner_id": runner_id,
        "from_backup": True,
        "done_count": 0,
        "skipped": (),
    }

    async def _fake_run_move(step: Any, *, leaving: set[str] | None = None) -> bool:
        committed = await manager._commit_move(step)
        return committed is not None

    manager._run_move = create_autospec(manager._run_move, side_effect=_fake_run_move)
    manager._note_progress = create_autospec(manager._note_progress, return_value=None)
    manager._workspace_name = create_autospec(manager._workspace_name, return_value="Alpha")

    with (
        patch.object(
            cm_move,
            "get_computer",
            create_autospec(
                cm_move.get_computer,
                return_value={"computer_id": source_id, "kind": "docker", "is_primary": False},
            ),
        ),
        patch.object(
            cm_move,
            "get_live_workspace_ids_for_computer",
            create_autospec(
                cm_move.get_live_workspace_ids_for_computer,
                side_effect=[[ws_id], []],
            ),
        ),
        patch.object(
            cm_move,
            "claim_workspace_move",
            create_autospec(cm_move.claim_workspace_move, return_value=step_move),
        ),
        patch.object(
            cm_move,
            "update_computer_move",
            create_autospec(cm_move.update_computer_move, return_value=None),
        ),
        patch.object(ws_move_svc, "commit_workspace_move", ws_move_db.commit_workspace_move),
        patch.object(
            ws_move_db,
            "get_workspace_move",
            create_autospec(ws_move_db.get_workspace_move, return_value=step_move),
        ),
        patch.object(ws_move_db, "folder_allocation", _fake_folder_allocation),
        patch.object(
            ws_move_db,
            "lock_user_egress_state",
            create_autospec(ws_move_db.lock_user_egress_state, return_value=None),
        ),
        patch.object(
            ws_move_db,
            "get_workspace_dir_names_for_computer",
            create_autospec(ws_move_db.get_workspace_dir_names_for_computer, return_value=set()),
        ),
        patch.object(
            ws_move_db,
            "bind_workspace_to_computer",
            create_autospec(
                ws_move_db.bind_workspace_to_computer,
                return_value={"dir_name": "Alpha"},
            ),
        ),
        patch.object(
            ws_move_db,
            "bump_workspace_version",
            create_autospec(ws_move_db.bump_workspace_version, return_value=None),
        ),
        patch.object(
            ws_move_db,
            "retire_workspace_grants",
            create_autospec(ws_move_db.retire_workspace_grants, return_value=None),
        ),
    ):
        await manager._move_across(comp_move)

    sharing_updates = [
        (sql, params) for sql, params in executed_sql if "UPDATE dalton_workspace_sharing" in sql
    ]
    thread_updates = [
        (sql, params) for sql, params in executed_sql if "UPDATE conversation_threads" in sql
    ]
    assert len(sharing_updates) == 1
    assert "SET shared = FALSE" in sharing_updates[0][0]
    assert sharing_updates[0][1] == (ws_id,)
    assert len(thread_updates) == 1
    assert thread_updates[0][1] == (ws_id,)
