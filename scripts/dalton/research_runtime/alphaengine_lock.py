"""AlphaEngine exclusive owner lock helpers.

Pure Python standard library used by
`scripts/dalton/research_runtime/host_connectors/alphaengine.py` (`:8951`) to
guard `.alphaengine.owner.lock` across process restarts.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import time
from typing import Any

DEFAULT_ALPHAENGINE_CACHE_DIR = Path("~/Library/Caches/dalton-researchdata-bridge")
DEFAULT_ALPHAENGINE_CACHE_FILENAME = "alphaengine_search_cache.sqlite3"
DEFAULT_BRIDGE_USAGE_FILE = Path("~/.cache/dalton/bridge-usage.json")
DEFAULT_ALPHAENGINE_USAGE_FILE = Path("~/Library/Logs/alphaengine_usage.jsonl")
DEFAULT_ALPHAENGINE_QUERY_LOG_DIR = Path("~/Library/Logs/alphaengine_search_queries")


class AlphaEngineLockBusyError(RuntimeError):
    """Raised when `.alphaengine.owner.lock` is already held by another owner process."""


class AlphaEngineStandbyError(RuntimeError):
    """Raised when an AlphaEngine service is in standby or does not hold `.alphaengine.owner.lock`."""


def resolve_alphaengine_asset_paths(
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Path]:
    """Resolve all four shared AlphaEngine disk asset paths + owner lock path canonically (§6.5 (3) #3)."""
    env = os.environ if environ is None else environ
    cache_dir_raw = str(env.get("DALTON_BRIDGE_CACHE_DIR") or "").strip()
    cache_dir = (
        Path(cache_dir_raw).expanduser().resolve()
        if cache_dir_raw
        else DEFAULT_ALPHAENGINE_CACHE_DIR.expanduser().resolve()
    )
    cache_db_raw = str(env.get("DALTON_ALPHAENGINE_CACHE_DB") or "").strip()
    cache_db = (
        Path(cache_db_raw).expanduser().resolve()
        if cache_db_raw
        else (cache_dir / DEFAULT_ALPHAENGINE_CACHE_FILENAME).resolve()
    )
    usage_file_raw = str(env.get("DALTON_BRIDGE_USAGE_FILE") or "").strip()
    usage_file = (
        Path(usage_file_raw).expanduser().resolve()
        if usage_file_raw
        else DEFAULT_BRIDGE_USAGE_FILE.expanduser().resolve()
    )
    ae_usage_raw = str(env.get("DALTON_ALPHAENGINE_USAGE_FILE") or "").strip()
    ae_usage_file = (
        Path(ae_usage_raw).expanduser().resolve()
        if ae_usage_raw
        else DEFAULT_ALPHAENGINE_USAGE_FILE.expanduser().resolve()
    )
    query_log_raw = str(env.get("DALTON_ALPHAENGINE_QUERY_LOG_DIR") or "").strip()
    query_log_dir = (
        Path(query_log_raw).expanduser().resolve()
        if query_log_raw
        else (ae_usage_file.parent / "alphaengine_search_queries").resolve()
    )
    return {
        "cache_db": cache_db,
        "usage_file": usage_file,
        "alphaengine_usage_file": ae_usage_file,
        "query_log_dir": query_log_dir,
        "owner_lock": resolve_alphaengine_lock_file(cache_db),
    }


def resolve_alphaengine_cache_db(
    *,
    cache_db: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    if cache_db is not None and str(cache_db).strip():
        return Path(cache_db).expanduser().resolve()
    return resolve_alphaengine_asset_paths(environ=environ)["cache_db"]


def resolve_alphaengine_lock_file(cache_db: Path | str) -> Path:
    """Return `<cache_dir>/.alphaengine.owner.lock` alongside `alphaengine_search_cache.sqlite3`."""
    return Path(cache_db).expanduser().resolve().parent / ".alphaengine.owner.lock"


def inspect_lock_holder(cache_db: Path | str) -> dict[str, Any]:
    """Non-blocking probe of `.alphaengine.owner.lock` to see whether a live process holds it."""
    lock_file = resolve_alphaengine_lock_file(cache_db)
    if not lock_file.exists():
        return {"locked": False, "lock_file": str(lock_file), "meta": None}
    meta: dict[str, Any] | None = None
    try:
        raw = lock_file.read_text(encoding="utf-8").strip()
        if raw:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                meta = parsed
    except (OSError, ValueError):
        meta = None
    try:
        fd = os.open(str(lock_file), os.O_RDWR)
    except OSError:
        return {"locked": False, "lock_file": str(lock_file), "meta": meta}
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return {"locked": False, "lock_file": str(lock_file), "meta": meta}
        except BlockingIOError:
            return {"locked": True, "lock_file": str(lock_file), "meta": meta}
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


class AlphaEngineOwnerLock:
    """Process-scoped exclusive `fcntl.flock` guard for AlphaEngine SQLite cache & usage ledgers."""

    def __init__(self, cache_db: Path | str, *, service_name: str = "alphaengine") -> None:
        self.cache_db = Path(cache_db).expanduser().resolve()
        self.lock_file = resolve_alphaengine_lock_file(self.cache_db)
        self.service_name = service_name
        self._lock_fd: int | None = None

    @property
    def held(self) -> bool:
        return self._lock_fd is not None

    def acquire(self, *, timeout_s: float = 2.0) -> None:
        if self._lock_fd is not None:
            return
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_file), os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        acquired = False
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise AlphaEngineLockBusyError(
                            f"AlphaEngine owner lock busy: {self.lock_file}"
                        ) from None
                    time.sleep(0.05)
            meta = {
                "pid": os.getpid(),
                "service": self.service_name,
                "cache_db": str(self.cache_db),
                "started_at": datetime.now(timezone.utc).isoformat(),
            }
            payload = (json.dumps(meta) + "\n").encode("utf-8")
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, payload)
            os.fsync(fd)
            self._lock_fd = fd
        except BaseException:
            if acquired:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def release(self) -> None:
        fd = self._lock_fd
        self._lock_fd = None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass


async def drain_and_release_alphaengine_owner_lock(
    *,
    stop_admission: Callable[[], None],
    cancel_pending_tasks: Callable[[], Awaitable[None]],
    mgmt_lock: asyncio.Lock | None,
    active_write_threads_fn: Callable[[], int],
    bg_tasks_fn: Callable[[], int] | None = None,
    release_lock: Callable[[], None],
    poll_interval_s: float = 0.01,
) -> None:
    """Unified AlphaEngine shutdown sequence for research host (:8951).

    Order is strictly enforced so a late disk write (SQLite cache, usage ledger publish,
    query log, or usage JSONL) can NEVER outlive `.alphaengine.owner.lock`:
      1. Stop admitting new AlphaEngine requests immediately.
      2. Cancel & await pending background search coroutines.
      3. Acquire `mgmt_lock` so any in-flight management task finishes completely.
      4. Inside `mgmt_lock`, re-sweep pending tasks and wait until ALL active OS write
         threads reach 0.
      5. Release `.alphaengine.owner.lock`.
    """
    stop_admission()
    await cancel_pending_tasks()

    async def _drain_and_release_under_mgmt_lock() -> None:
        await cancel_pending_tasks()
        while True:
            wt = int(active_write_threads_fn())
            bg = int(bg_tasks_fn()) if bg_tasks_fn is not None else 0
            if wt <= 0 and bg <= 0:
                break
            await asyncio.sleep(poll_interval_s)
        release_lock()

    if mgmt_lock is not None:
        async with mgmt_lock:
            await _drain_and_release_under_mgmt_lock()
    else:
        await _drain_and_release_under_mgmt_lock()


__all__ = [
    "AlphaEngineLockBusyError",
    "AlphaEngineOwnerLock",
    "AlphaEngineStandbyError",
    "DEFAULT_ALPHAENGINE_CACHE_DIR",
    "DEFAULT_ALPHAENGINE_CACHE_FILENAME",
    "DEFAULT_ALPHAENGINE_QUERY_LOG_DIR",
    "DEFAULT_ALPHAENGINE_USAGE_FILE",
    "DEFAULT_BRIDGE_USAGE_FILE",
    "drain_and_release_alphaengine_owner_lock",
    "inspect_lock_holder",
    "resolve_alphaengine_asset_paths",
    "resolve_alphaengine_cache_db",
    "resolve_alphaengine_lock_file",
]
