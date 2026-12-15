"""Defer HookOutboxDrainer startup until the local loopback HTTP port accepts connections."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import create_autospec, patch

import pytest

from src.dalton.services import loopback_ready
from src.dalton.services.loopback_ready import (
    cancel_deferred_outbox_drainer_start,
    deferred_outbox_drainer_lifespan,
    parse_loopback_host_port,
    start_outbox_drainer_when_loopback_ready,
)
from src.server.services import hook_outbox
from src.server.services.runs import restart_drain
from src.server.services.hook_outbox import HookOutboxDrainer

COMPUTER_ID = "63400000-0000-4000-8000-000000000001"
SANDBOX_ID = "sb-634-test"


# ---------------------------------------------------------------------------
# P9: Loopback HTTP readiness before HookOutboxDrainer starts
# ---------------------------------------------------------------------------


def test_parse_loopback_host_port():
    assert parse_loopback_host_port("http://127.0.0.1:8000") == ("127.0.0.1", 8000)
    assert parse_loopback_host_port("http://127.0.0.1") == ("127.0.0.1", 80)
    assert parse_loopback_host_port("https://localhost") == ("localhost", 443)
    with pytest.raises(ValueError, match="missing host"):
        parse_loopback_host_port("/relative/path")


class _FakeStreamWriter:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


@pytest.mark.asyncio
async def test_p9_delivery_does_not_fire_before_port_ready_and_fires_after():
    """Outbox delivery stays silent while loopback port refuses connections, then
    starts and delivers once the port accepts connections."""
    port_ready = False
    probe_calls: list[tuple[str, int]] = []
    delivered: list[str] = []
    delivered_event = asyncio.Event()

    async def fake_open_connection(host: str, port: int):
        probe_calls.append((host, port))
        if not port_ready:
            raise ConnectionRefusedError("Connect call failed")
        return object(), _FakeStreamWriter()

    hook_type = "test_p9_loopback_delivery"

    async def fake_executor(job: dict) -> None:
        delivered.append(str(job["hook_outbox_id"]))
        delivered_event.set()

    pending_jobs = [
        {
            "hook_outbox_id": "job-p9-1",
            "hook_type": hook_type,
            "attempts": 1,
            "run_id": "run-1",
            "payload": {},
        }
    ]

    async def fake_claim(**_kwargs):
        if pending_jobs:
            return [pending_jobs.pop(0)]
        return []

    drainer = HookOutboxDrainer()
    drainer._sweeps = ()

    with (
        patch.dict(hook_outbox._EXECUTORS, {hook_type: fake_executor}),
        patch.object(
            restart_drain,
            "draining",
            create_autospec(restart_drain.draining, return_value=False),
        ),
        patch.object(
            loopback_ready.asyncio,
            "open_connection",
            create_autospec(asyncio.open_connection, side_effect=fake_open_connection),
        ),
        patch.object(
            hook_outbox.outbox_db,
            "claim_outbox_jobs",
            create_autospec(hook_outbox.outbox_db.claim_outbox_jobs, side_effect=fake_claim),
        ),
        patch.object(
            hook_outbox.outbox_db,
            "ack_outbox_job",
            create_autospec(hook_outbox.outbox_db.ack_outbox_job, return_value=True),
        ),
    ):
        starter = start_outbox_drainer_when_loopback_ready(
            drainer,
            url="http://127.0.0.1:8000",
            timeout_s=5.0,
            poll_interval_s=0.01,
        )
        try:
            # Wait through several failed probes: port is NOT ready yet.
            await asyncio.sleep(0.05)
            assert len(probe_calls) >= 2
            assert all(target == ("127.0.0.1", 8000) for target in probe_calls)
            assert drainer._task is None
            assert delivered == []

            # Simulate Uvicorn opening 127.0.0.1:8000 after lifespan yield.
            port_ready = True
            await asyncio.wait_for(starter, timeout=2.0)
            await asyncio.wait_for(delivered_event.wait(), timeout=2.0)

            assert drainer._task is not None
            assert delivered == ["job-p9-1"]
        finally:
            await cancel_deferred_outbox_drainer_start(starter)
            await drainer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "probe_exc",
    [
        pytest.param(ConnectionRefusedError("refused"), id="connection-refused"),
        pytest.param(RuntimeError("unexpected probe error"), id="unexpected-exception"),
    ],
)
async def test_p9_starts_drainer_after_timeout_when_port_never_ready(probe_exc: Exception):
    async def always_failing(host: str, port: int):
        raise probe_exc

    drainer = create_autospec(HookOutboxDrainer, instance=True)
    drainer._stopping = asyncio.Event()

    with (
        patch.object(
            restart_drain,
            "draining",
            create_autospec(restart_drain.draining, return_value=False),
        ),
        patch.object(
            loopback_ready.asyncio,
            "open_connection",
            create_autospec(asyncio.open_connection, side_effect=always_failing),
        ),
    ):
        starter = start_outbox_drainer_when_loopback_ready(
            drainer,
            url="http://127.0.0.1:8000",
            timeout_s=0.05,
            poll_interval_s=0.01,
        )
        await asyncio.wait_for(starter, timeout=2.0)

    drainer.start.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_mode", ["cancel", "drainer_stop"])
async def test_p9_shutdown_before_ready_never_starts_drainer(stop_mode: str):
    async def always_refused(host: str, port: int):
        raise ConnectionRefusedError(f"{host}:{port} refused")

    drainer = HookOutboxDrainer()
    drainer.start = create_autospec(drainer.start)

    with (
        patch.object(
            restart_drain,
            "draining",
            create_autospec(restart_drain.draining, return_value=False),
        ),
        patch.object(
            loopback_ready.asyncio,
            "open_connection",
            create_autospec(asyncio.open_connection, side_effect=always_refused),
        ),
    ):
        starter = start_outbox_drainer_when_loopback_ready(
            drainer,
            url="http://127.0.0.1:8000",
            timeout_s=5.0,
            poll_interval_s=0.01,
        )
        await asyncio.sleep(0.03)
        if stop_mode == "cancel":
            await cancel_deferred_outbox_drainer_start(starter)
        else:
            await drainer.stop()
            await asyncio.wait_for(starter, timeout=2.0)

    drainer.start.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["restart_drain_active", "restart_drain_during_wait", "drainer_already_stopping"])
async def test_p9_drain_or_pre_stopped_drainer_never_starts(mode: str):
    """Once restart_drain is active or drainer._stopping is already set, the
    deferred starter does not clear _stopping and never starts the drainer."""
    is_draining = mode == "restart_drain_active"
    port_ready = mode != "restart_drain_during_wait"

    async def fake_open(host: str, port: int):
        if not port_ready:
            raise ConnectionRefusedError("not ready yet")
        return object(), _FakeStreamWriter()

    drainer = HookOutboxDrainer()
    drainer.start = create_autospec(drainer.start)
    if mode == "drainer_already_stopping":
        drainer._stopping.set()

    with (
        patch.object(
            restart_drain,
            "draining",
            create_autospec(restart_drain.draining, side_effect=lambda: is_draining),
        ),
        patch.object(
            loopback_ready.asyncio,
            "open_connection",
            create_autospec(asyncio.open_connection, side_effect=fake_open),
        ),
    ):
        starter = start_outbox_drainer_when_loopback_ready(
            drainer,
            url="http://127.0.0.1:8000",
            timeout_s=5.0,
            poll_interval_s=0.01,
        )
        if mode == "restart_drain_during_wait":
            await asyncio.sleep(0.03)
            is_draining = True
            port_ready = True
        await asyncio.wait_for(starter, timeout=2.0)

    drainer.start.assert_not_called()
    if mode == "drainer_already_stopping":
        assert drainer._stopping.is_set()


@pytest.mark.asyncio
async def test_p9_lifespan_scope_cancels_starter_on_startup_exception():
    """Any exception during startup (e.g. MCP gateway validation) inside the
    deferred_outbox_drainer_lifespan scope cancels the waiter task."""
    async def always_refused(host: str, port: int):
        raise ConnectionRefusedError("not listening yet")

    drainer = HookOutboxDrainer()
    drainer.start = create_autospec(drainer.start)
    captured_task: asyncio.Task[None] | None = None

    with (
        patch.object(
            restart_drain,
            "draining",
            create_autospec(restart_drain.draining, return_value=False),
        ),
        patch.object(
            loopback_ready.asyncio,
            "open_connection",
            create_autospec(asyncio.open_connection, side_effect=always_refused),
        ),
    ):
        with pytest.raises(RuntimeError, match="mcp gateway init failed"):
            async with deferred_outbox_drainer_lifespan(
                drainer,
                url="http://127.0.0.1:8000",
                timeout_s=5.0,
                poll_interval_s=0.01,
            ) as task:
                captured_task = task
                await asyncio.sleep(0.02)
                raise RuntimeError("mcp gateway init failed")

    assert captured_task is not None and captured_task.done()
    drainer.start.assert_not_called()


def test_p9_lifespan_preserves_recovery_scan_and_defers_drainer_until_yield():
    source = Path("src/server/app/lifespan.py").read_text(encoding="utf-8")
    scan_pos = source.index("await scanner.scan_once(assume_dead=True)")
    scope_pos = source.index("deferred_outbox_drainer_lifespan(HookOutboxDrainer.get_instance())")
    yield_pos = source.index("yield  # Server is running")

    assert scan_pos < scope_pos < yield_pos
    assert "HookOutboxDrainer.get_instance().start()" not in source
