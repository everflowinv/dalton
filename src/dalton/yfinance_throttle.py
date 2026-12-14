"""Process-wide concurrency bound and 429 pause for Yahoo Finance (yfinance)."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

from yfinance.exceptions import YFRateLimitError

logger = logging.getLogger(__name__)

# Single source of truth for per-process snapshot concurrency; also imported
# by ``src/dalton/watchlist/metrics.py``.
MAX_SNAPSHOT_SYMBOL_CONCURRENCY = 12
RATE_LIMIT_PAUSE_SECONDS = 60.0


def _is_yf_rate_limit(exc: BaseException) -> bool:
    """True when *exc* or its cause/context chain contains ``YFRateLimitError``."""
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, YFRateLimitError):
            return True
        if cur.__cause__ is not None:
            stack.append(cur.__cause__)
        if cur.__context__ is not None:
            stack.append(cur.__context__)
    return False


class YFinanceThrottle:
    """Process-wide Yahoo snapshot semaphore and 429 rate-limit pause."""

    def __init__(
        self,
        *,
        max_concurrency: int = MAX_SNAPSHOT_SYMBOL_CONCURRENCY,
        pause_seconds: float = RATE_LIMIT_PAUSE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_concurrency = max_concurrency
        self._pause_seconds = pause_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._paused_until: float | None = None
        self._semaphore: asyncio.Semaphore | None = None
        self._semaphore_loop: asyncio.AbstractEventLoop | None = None

    def is_paused(self) -> bool:
        with self._lock:
            return self._paused_until is not None and self._clock() < self._paused_until

    def note_exception(self, exc: BaseException) -> bool:
        """Start the pause (logging once) and return True on ``YFRateLimitError``."""
        if not _is_yf_rate_limit(exc):
            return False
        started = False
        with self._lock:
            now = self._clock()
            if self._paused_until is None or now >= self._paused_until:
                self._paused_until = now + self._pause_seconds
                started = True
        if started:
            logger.warning(
                "yfinance.rate_limited | pausing Yahoo requests for %ds",
                int(self._pause_seconds),
            )
        return True

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._semaphore is None or self._semaphore_loop is not loop:
            self._semaphore = asyncio.Semaphore(self._max_concurrency)
            self._semaphore_loop = loop
        return self._semaphore

    async def fetch_snapshots(
        self,
        symbols: Sequence[str],
        fetch_fn: Callable[[str], dict[str, Any] | None],
    ) -> list[dict[str, Any] | None]:
        if not symbols or self.is_paused():
            return [None] * len(symbols)
        sem = self._get_semaphore()

        async def _one(api: str) -> dict[str, Any] | None:
            if self.is_paused():
                return None
            async with sem:
                if self.is_paused():
                    return None
                try:
                    return await asyncio.to_thread(fetch_fn, api)
                except Exception as exc:
                    if self.note_exception(exc):
                        return None
                    raise

        return list(await asyncio.gather(*(_one(api) for api in symbols)))


_throttle = YFinanceThrottle()


def is_rate_limited() -> bool:
    """True while the process-wide Yahoo 429 pause is active."""
    return _throttle.is_paused()


def note_rate_limit(exc: BaseException) -> bool:
    """Record a ``YFRateLimitError`` and return True if *exc* was rate-limited."""
    return _throttle.note_exception(exc)


def fetch_history_frame(ticker: Any, kwargs: dict[str, Any]) -> Any:
    """Run ``ticker.history(**kwargs)``, tripping the pause on ``YFRateLimitError``."""
    if _throttle.is_paused():
        return None
    try:
        return ticker.history(**kwargs)
    except Exception as exc:
        if _throttle.note_exception(exc):
            return None
        raise


async def fetch_snapshots_throttled(
    symbols: Sequence[str],
    fetch_fn: Callable[[str], dict[str, Any] | None],
) -> list[dict[str, Any] | None]:
    """Fetch Yahoo snapshots through the process-wide semaphore and 429 pause."""
    return await _throttle.fetch_snapshots(symbols, fetch_fn)
