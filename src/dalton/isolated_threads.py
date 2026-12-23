"""Thread pools of their own for work that must not share asyncio's default pool.

The default pool has a dozen threads per worker. A long watch list asks Yahoo for
one symbol per thread, and while those ran, the login keys' refresh waited behind
them and every signed-in request waited for it.
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any

LOGIN_KEYS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="dalton-login-keys")
MARKET_QUOTES = ThreadPoolExecutor(max_workers=8, thread_name_prefix="dalton-quotes")


async def run_in(pool: ThreadPoolExecutor, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """``asyncio.to_thread``, on ``pool``."""
    call = partial(contextvars.copy_context().run, fn, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(pool, call)
