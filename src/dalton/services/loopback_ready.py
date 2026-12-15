"""Defer loopback HTTP outbox draining until the local server port listens.

During FastAPI lifespan startup (before ``yield``), Uvicorn has not yet bound
the listening socket for ``SERVER_LOOPBACK_URL`` (typically ``127.0.0.1:8000``).
Starting ``HookOutboxDrainer`` before ``yield`` causes startup recovery jobs
(e.g. ``restart_resume``) to POST to ``SERVER_LOOPBACK_URL`` and immediately
fail with connection-refused errors until startup finishes.

This module polls TCP connectability on ``SERVER_LOOPBACK_URL`` (bounded by a
module constant timeout) before starting the drainer, while respecting existing
restart-drain / drainer-stop states and cancelling the waiter on any startup or
shutdown exit.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

LOOPBACK_READY_TIMEOUT_S: float = 30.0
LOOPBACK_READY_POLL_INTERVAL_S: float = 0.2
LOOPBACK_READY_CONNECT_TIMEOUT_S: float = 1.0


def parse_loopback_host_port(url: str) -> tuple[str, int]:
    """Extract ``(host, port)`` from a loopback HTTP(S) base URL."""
    parsed = urlsplit(url.strip())
    host = parsed.hostname
    if not host:
        raise ValueError(f"Invalid loopback URL (missing host): {url!r}")
    port = parsed.port
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    return host, port


def _is_draining_or_stopping(drainer: Any) -> bool:
    from src.server.services.runs import restart_drain

    if restart_drain.draining():
        return True
    stop_event = getattr(drainer, "_stopping", None)
    return isinstance(stop_event, asyncio.Event) and stop_event.is_set()


async def wait_for_loopback_ready(
    url: str | None = None,
    *,
    timeout_s: float = LOOPBACK_READY_TIMEOUT_S,
    poll_interval_s: float = LOOPBACK_READY_POLL_INTERVAL_S,
    connect_timeout_s: float = LOOPBACK_READY_CONNECT_TIMEOUT_S,
    stop_event: asyncio.Event | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> bool:
    """Wait until ``url`` accepts a TCP connection, or until ``timeout_s`` elapses.

    Any probe exception (besides ``CancelledError``) is treated as temporarily
    unreachable until the deadline expires. Returns ``True`` once connectable,
    or ``False`` if stopped or timed out first.
    """
    if url is None:
        from src.config.env import SERVER_LOOPBACK_URL

        url = SERVER_LOOPBACK_URL

    try:
        host, port = parse_loopback_host_port(url)
    except ValueError as exc:
        logger.warning(
            "[LoopbackReady] %s; proceeding without waiting for listener", exc
        )
        return False

    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, float(timeout_s))
    poll = max(0.01, float(poll_interval_s))
    connect_cap = max(0.05, float(connect_timeout_s))

    while True:
        if (stop_event is not None and stop_event.is_set()) or (
            should_stop is not None and should_stop()
        ):
            return False

        remaining = deadline - loop.time()
        attempt_timeout = min(connect_cap, max(0.05, remaining)) if remaining > 0 else 0.05
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port),
                timeout=attempt_timeout,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        else:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            return True

        remaining = deadline - loop.time()
        if remaining <= 0:
            return False

        sleep_s = min(poll, remaining)
        if stop_event is not None:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=sleep_s)
                return False
            except TimeoutError:
                pass
        else:
            await asyncio.sleep(sleep_s)


def start_outbox_drainer_when_loopback_ready(
    drainer: Any,
    *,
    url: str | None = None,
    timeout_s: float = LOOPBACK_READY_TIMEOUT_S,
    poll_interval_s: float = LOOPBACK_READY_POLL_INTERVAL_S,
    connect_timeout_s: float = LOOPBACK_READY_CONNECT_TIMEOUT_S,
) -> asyncio.Task[None]:
    """Start ``drainer`` in a background task once the loopback HTTP port listens."""
    raw_stop = getattr(drainer, "_stopping", None)
    stop_event = raw_stop if isinstance(raw_stop, asyncio.Event) else None

    async def _wait_and_start() -> None:
        if _is_draining_or_stopping(drainer):
            return
        ready = await wait_for_loopback_ready(
            url,
            timeout_s=timeout_s,
            poll_interval_s=poll_interval_s,
            connect_timeout_s=connect_timeout_s,
            stop_event=stop_event,
            should_stop=lambda: _is_draining_or_stopping(drainer),
        )
        if _is_draining_or_stopping(drainer):
            return
        if not ready:
            logger.warning(
                "Loopback HTTP listener was not reachable within %.1fs; "
                "starting HookOutboxDrainer anyway",
                timeout_s,
            )
        try:
            drainer.start()
            logger.info("HookOutboxDrainer started")
        except Exception as exc:
            logger.warning(f"Failed to start HookOutboxDrainer: {exc}")

    return asyncio.create_task(
        _wait_and_start(),
        name="dalton-hook-outbox-loopback-wait",
    )


async def cancel_deferred_outbox_drainer_start(
    task: asyncio.Task[None] | None,
) -> None:
    """Cancel and await a pending deferred drainer start task during shutdown."""
    if task is None:
        return
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@asynccontextmanager
async def deferred_outbox_drainer_lifespan(
    drainer: Any,
    *,
    url: str | None = None,
    timeout_s: float = LOOPBACK_READY_TIMEOUT_S,
    poll_interval_s: float = LOOPBACK_READY_POLL_INTERVAL_S,
    connect_timeout_s: float = LOOPBACK_READY_CONNECT_TIMEOUT_S,
) -> AsyncIterator[asyncio.Task[None]]:
    """Scope the deferred drainer starter so any startup failure or shutdown cancels it."""
    task = start_outbox_drainer_when_loopback_ready(
        drainer,
        url=url,
        timeout_s=timeout_s,
        poll_interval_s=poll_interval_s,
        connect_timeout_s=connect_timeout_s,
    )
    try:
        yield task
    finally:
        await cancel_deferred_outbox_drainer_start(task)
