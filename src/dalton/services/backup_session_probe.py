"""Post-failure runtime state probe for machine-wide workspace backups.

When mirroring a computer's workspaces or sweeping changed projects fails, a
single direct ``runtime.refresh_state()`` call under a short timeout checks
whether the runtime handle captured before the failing operation can still
answer. If no runtime is attached or the probe raises/times out, the caller
stops iterating over the remaining workspaces on that computer so they stay
pending for the next backup instead of recording cascading per-workspace
failures.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Any

logger = logging.getLogger(__name__)

BACKUP_SESSION_PROBE_TIMEOUT_S: float = 10.0


def backup_probe_target(session_or_runtime: Any) -> Any:
    """Return the runtime object from a session, sandbox, or runtime handle."""
    if session_or_runtime is None:
        return None
    if callable(getattr(session_or_runtime, "refresh_state", None)):
        return session_or_runtime
    sandbox = getattr(session_or_runtime, "sandbox", None)
    if sandbox is not None:
        return getattr(sandbox, "runtime", None)
    return getattr(session_or_runtime, "runtime", None)


async def _probe_runtime_failure_reason(
    session_or_runtime: Any,
    *,
    timeout_s: float | None = None,
) -> str | None:
    """Probe ``runtime.refresh_state()`` once; return ``None`` if alive, else a reason."""
    effective_timeout = (
        BACKUP_SESSION_PROBE_TIMEOUT_S if timeout_s is None else timeout_s
    )
    runtime = backup_probe_target(session_or_runtime)
    if runtime is None:
        return "no runtime attached"
    try:
        await asyncio.wait_for(runtime.refresh_state(), timeout=effective_timeout)
    except TimeoutError:
        return f"timed out after {effective_timeout:g}s"
    except Exception as exc:  # noqa: BLE001 - any probe error stops remaining backups
        return f"{type(exc).__name__}: {exc}"
    return None


async def probe_backup_session_alive(
    session_or_runtime: Any,
    *,
    computer_id: str | None = None,
    timeout_s: float | None = None,
    context: str | None = None,
) -> bool:
    """Check once whether ``runtime.refresh_state()`` succeeds within ``timeout_s``.

    Calls ``runtime.refresh_state()`` directly without retries, reconnects, or
    liveness classification. Returns ``True`` to continue, or ``False`` (with a
    single warning log) when no runtime is attached, the call raises, or it
    times out.
    """
    reason = await _probe_runtime_failure_reason(
        session_or_runtime, timeout_s=timeout_s
    )
    if reason is None:
        return True
    if context:
        logger.warning(
            "[backup-sweep] computer %s: %s; runtime state probe failed (%s); "
            "skipping fallback backup",
            computer_id or "unknown",
            context,
            reason,
        )
    else:
        logger.warning(
            "File backup runtime state probe failed on computer %s (%s); "
            "stopping remaining backups",
            computer_id or "unknown",
            reason,
        )
    return False


async def stop_remaining_backups(
    probe_runtime: Any,
    computer_id: str,
    ordered: Sequence[str],
    index: int,
    *,
    failed: bool,
    strict: bool = False,
    failures: list[str] | None = None,
    unsaved: list[Any] | None = None,
    timeout_s: float | None = None,
) -> bool:
    """Return ``True`` when the caller should stop mirroring remaining workspaces.

    Only probes when ``failed`` is ``True`` and there are remaining workspaces
    after ``index``. On probe failure, logs one warning summarizing the reason
    and skipped count, and in strict mode appends the skipped workspaces to
    ``failures`` while clearing ``unsaved`` so the caller reports no partial
    file list.
    """
    if not failed:
        return False
    remaining = ordered[index + 1 :]
    if not remaining:
        return False
    reason = await _probe_runtime_failure_reason(probe_runtime, timeout_s=timeout_s)
    if reason is None:
        return False
    logger.warning(
        "File backup runtime state probe failed on computer %s (%s); "
        "skipping remaining %d workspace(s) until the next backup",
        computer_id,
        reason,
        len(remaining),
    )
    if strict and failures is not None:
        for ws_id in remaining:
            failures.append(f"{ws_id}: skipped after runtime state probe failed")
        if unsaved is not None:
            unsaved.clear()
    return True
