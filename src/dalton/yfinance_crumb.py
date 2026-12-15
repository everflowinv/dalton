"""Keep yfinance from reusing a rate-limit answer as its crumb.

When Yahoo answers ``getcrumb`` with 429, yfinance 1.8 stores the response
body as its crumb before raising ``YFRateLimitError``, then reuses that crumb
on every later request in the process: every Yahoo call fails until restart.
``install()`` wraps both crumb fetchers so a rate-limited fetch leaves no
crumb behind and the next request mints a fresh one. The wrapped methods run
under yfinance's own cookie lock, so the reset cannot race a fresh crumb.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any

from yfinance.data import YfData
from yfinance.exceptions import YFRateLimitError

_FETCHERS = ("_get_crumb_basic", "_get_crumb_csrf")


def _forget_crumb_on_rate_limit(fetch: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fetch)
    def wrapper(self: YfData, *args: Any, **kwargs: Any) -> Any:
        try:
            return fetch(self, *args, **kwargs)
        except YFRateLimitError:
            self._crumb = None
            from src.dalton.yahoo_cooldown import record_yahoo_rate_limit

            record_yahoo_rate_limit()
            raise

    wrapper._dalton_forgets_crumb = True  # type: ignore[attr-defined]
    return wrapper


def install() -> None:
    """Wrap yfinance's crumb fetchers once per process."""
    for name in _FETCHERS:
        fetch = getattr(YfData, name)
        if not getattr(fetch, "_dalton_forgets_crumb", False):
            setattr(YfData, name, _forget_crumb_on_rate_limit(fetch))
