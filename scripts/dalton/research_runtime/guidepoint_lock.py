"""Guidepoint exclusive owner lock and token path helpers.

Pure Python standard library so `host_connectors/guidepoint.py` keeps an exclusive
process lock across research-host restarts.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import time


class GuidepointTokenLockBusyError(RuntimeError):
    """Raised when `.guidepoint.owner.lock` is already held by another process."""


class GuidepointStandbyError(RuntimeError):
    """Raised when the Guidepoint connector does not currently hold the token lock."""


def resolve_guidepoint_tokens_file(
    *,
    data_root: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the canonical Guidepoint OAuth token JSON path."""
    env = os.environ if environ is None else environ
    explicit = (
        str(env.get("GUIDEPOINT_TOKENS_FILE") or "").strip()
        or str(env.get("DALTON_GUIDEPOINT_TOKENS_FILE") or "").strip()
    )
    if explicit:
        return Path(explicit).expanduser().resolve()
    if data_root is not None:
        base = Path(data_root).expanduser().resolve()
    else:
        raw_home = str(env.get("DALTON_RESEARCH_HOME") or "").strip()
        if raw_home:
            base = Path(raw_home).expanduser().resolve()
        else:
            base = (Path.home() / "Library" / "Application Support" / "Everflow" / "research").resolve()
    return base / "config" / "guidepoint_mcp_tokens.json"


def resolve_guidepoint_lock_file(token_file: Path | str) -> Path:
    """Return the shared `.guidepoint.owner.lock` path alongside `token_file`."""
    return Path(token_file).expanduser().resolve().parent / ".guidepoint.owner.lock"


class GuidepointOwnerLock:
    """Process-scoped exclusive `fcntl.flock` guard for `guidepoint_mcp_tokens.json`."""

    def __init__(self, token_file: Path | str, *, service_name: str = "guidepoint") -> None:
        self.token_file = Path(token_file).expanduser().resolve()
        self.lock_file = resolve_guidepoint_lock_file(self.token_file)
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
                        raise GuidepointTokenLockBusyError(
                            f"Guidepoint token owner lock busy: {self.lock_file}"
                        ) from None
                    time.sleep(0.05)
            meta = {
                "pid": os.getpid(),
                "service": self.service_name,
                "token_file": str(self.token_file),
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


__all__ = [
    "GuidepointOwnerLock",
    "GuidepointStandbyError",
    "GuidepointTokenLockBusyError",
    "resolve_guidepoint_lock_file",
    "resolve_guidepoint_tokens_file",
]
