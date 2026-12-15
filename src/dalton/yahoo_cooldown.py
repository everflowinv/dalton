"""Process-local Yahoo Finance rate-limit detection and cooldown state.

Kept free of ``src.data_client`` imports so ``src/data_client/*`` hooks and
``src/dalton/market_data_fallback.py`` can share it without circular imports.
"""

from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger(__name__)

# Cooldown after Yahoo returns YFRateLimitError / HTTP 429: during this window
# fallback paths skip FMP so a Yahoo rate-limit wave cannot burn FMP's daily
# free quota.
# 进程内冷却：每个后端进程各自判断，进程重启后清零，可接受。
YAHOO_RATE_LIMIT_COOLDOWN_SECONDS: int = 10 * 60

_yahoo_rate_limit_lock = threading.Lock()
_yahoo_rate_limited_until: float = 0.0


class YahooRateLimited(RuntimeError):
    """Raised when a profile fallback skips FMP during a Yahoo 429 cooldown."""


def is_rate_limit_error(
    exc: BaseException,
    *,
    _seen: set[int] | None = None,
) -> bool:
    """True when yfinance reports HTTP 429 / rate limiting."""
    seen = _seen if _seen is not None else set()
    if id(exc) in seen:
        return False
    seen.add(id(exc))
    if type(exc).__name__ in ("FMPRequestError", "FmpQuotaExhausted"):
        return False
    if "status_code = 429" in str(exc) or getattr(exc, "status_code", None) == 429:
        return True
    response = getattr(exc, "response", None)
    if response is not None and getattr(response, "status_code", None) == 429:
        return True
    try:
        from yfinance.exceptions import YFRateLimitError

        if isinstance(exc, YFRateLimitError):
            return True
    except ImportError:
        pass
    for chained in (exc.__cause__, exc.__context__):
        if chained is not None and is_rate_limit_error(chained, _seen=seen):
            return True
    return False


def record_yahoo_rate_limit(
    cooldown_seconds: float = YAHOO_RATE_LIMIT_COOLDOWN_SECONDS,
) -> float:
    """Record a Yahoo rate-limit hit and extend the process-local cooldown."""
    global _yahoo_rate_limited_until
    until = time.monotonic() + max(0.0, float(cooldown_seconds))
    with _yahoo_rate_limit_lock:
        if until > _yahoo_rate_limited_until:
            _yahoo_rate_limited_until = until
        return _yahoo_rate_limited_until


def note_yahoo_error(exc: BaseException) -> bool:
    """Record Yahoo cooldown and return True when *exc* is a Yahoo 429 / YFRateLimitError."""
    if not is_rate_limit_error(exc):
        return False
    record_yahoo_rate_limit()
    return True


def is_yahoo_rate_limited() -> bool:
    """Whether Yahoo Finance is currently inside its rate-limit cooldown window."""
    now = time.monotonic()
    with _yahoo_rate_limit_lock:
        return now < _yahoo_rate_limited_until


def should_skip_fmp_on_yahoo_rate_limit(context: str = "snapshot") -> bool:
    """Whether an FMP fallback should be skipped because Yahoo is in cooldown."""
    if not is_yahoo_rate_limited():
        return False
    logger.warning(
        "market_data.fallback | skipping fmp (yahoo rate-limited) context=%s",
        context,
    )
    return True
