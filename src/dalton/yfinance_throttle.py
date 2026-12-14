"""Process-wide thread pool bounding concurrent Yahoo Finance snapshot fetches."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import TypeVar

# Single source of truth for per-process snapshot concurrency; also imported
# by ``src/dalton/watchlist/metrics.py``.
MAX_SNAPSHOT_SYMBOL_CONCURRENCY = 12

_SNAPSHOT_EXECUTOR = ThreadPoolExecutor(
    max_workers=MAX_SNAPSHOT_SYMBOL_CONCURRENCY,
    thread_name_prefix="yf-snapshot",
)

_T = TypeVar("_T")


async def fetch_snapshots_throttled(
    symbols: Sequence[str],
    fetch_fn: Callable[[str], _T],
) -> list[_T]:
    """Run ``fetch_fn`` per symbol on the shared Yahoo snapshot thread pool.

    Threads themselves enforce the concurrency cap, so cancelling an awaiting
    coroutine (e.g. ``asyncio.wait_for``) cannot free a slot while the
    underlying Yahoo request is still running.
    """
    loop = asyncio.get_running_loop()
    return list(
        await asyncio.gather(
            *(loop.run_in_executor(_SNAPSHOT_EXECUTOR, fetch_fn, api) for api in symbols)
        )
    )
