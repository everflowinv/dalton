"""Process-wide concurrency bound and 429 pause for Yahoo Finance (yfinance).

Opening a watchlist page fires snapshot requests for hundreds of tickers at
once across several concurrent HTTP calls. Bounding all Yahoo snapshot fetches
in the process behind one shared semaphore prevents a single page load from
bursting Yahoo into HTTP 429, and pausing process-wide for a short window on
the first 429 stops the rest of the batch and chart fetches from hammering a
rate-limited endpoint.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

logger = logging.getLogger(__name__)

# Single source of truth for per-process snapshot concurrency; also imported
# by ``src/dalton/watchlist/metrics.py``.
MAX_SNAPSHOT_SYMBOL_CONCURRENCY = 12
RATE_LIMIT_PAUSE_SECONDS = 60.0


def _is_rate_limit_text(text: str) -> bool:
    lower = text.lower()
    return (
        "too many requests" in lower
        or "status_code = 429" in lower
        or "http error 429" in lower
        or "http 429" in lower
    )


def is_rate_limit_error(exc: BaseException) -> bool:
    """True when *exc* (or its cause/context chain) signals a Yahoo HTTP 429."""
    try:
        from yfinance.exceptions import YFRateLimitError
    except ImportError:
        YFRateLimitError = None  # type: ignore[assignment]

    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if YFRateLimitError is not None and isinstance(cur, YFRateLimitError):
            return True
        if getattr(cur, "status_code", None) == 429:
            return True
        response = getattr(cur, "response", None)
        if response is not None and getattr(response, "status_code", None) == 429:
            return True
        if _is_rate_limit_text(str(cur)):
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

    def trigger_pause(self, *, reason: str = "429") -> bool:
        """Start the pause window if not already active; log once on start.

        Returns True when this call started a new pause window.
        """
        started = False
        with self._lock:
            now = self._clock()
            if self._paused_until is None or now >= self._paused_until:
                self._paused_until = now + self._pause_seconds
                started = True
        if started:
            logger.warning(
                "yfinance.rate_limited | pausing Yahoo requests for %ds reason=%s",
                int(self._pause_seconds),
                reason,
            )
        return started

    def note_exception(self, exc: BaseException) -> bool:
        """Return True and start the pause when *exc* is a Yahoo 429."""
        if not is_rate_limit_error(exc):
            return False
        self.trigger_pause(reason=type(exc).__name__)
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


class _YFRateLimitLogWatcher(logging.Handler):
    """Start the process-wide pause when yfinance logs a 429 without raising."""

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < logging.WARNING:
            return
        try:
            msg = record.getMessage()
        except Exception:
            return
        if _is_rate_limit_text(msg):
            _throttle.trigger_pause(reason="yfinance_log_429")


def _install_log_watcher() -> None:
    yf_logger = logging.getLogger("yfinance")
    if not any(isinstance(h, _YFRateLimitLogWatcher) for h in yf_logger.handlers):
        yf_logger.addHandler(_YFRateLimitLogWatcher())


_install_log_watcher()


def is_rate_limited() -> bool:
    """True while the process-wide Yahoo 429 pause is active."""
    return _throttle.is_paused()


def note_rate_limit(exc: BaseException) -> bool:
    """Record a Yahoo 429 from *exc* and return True if it was rate-limited."""
    return _throttle.note_exception(exc)


def fetch_history_frame(ticker: Any, kwargs: dict[str, Any]) -> Any:
    """Run ``ticker.history(**kwargs)``, tripping the pause on 429."""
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
