"""Clear a crumb yfinance kept from a rate-limited answer.

When Yahoo answers ``getcrumb`` with 429, yfinance stores the response text
("Too Many Requests") as its crumb before raising, then reuses that crumb on
every later request in the process. Every Yahoo call then fails until the
process restarts. Dropping a crumb that is not a real token makes the next
request mint a fresh one.
"""

from __future__ import annotations

import logging

from yfinance.data import YfData

logger = logging.getLogger(__name__)


def _is_poisoned(crumb: object) -> bool:
    if crumb is None:
        return False
    text = str(crumb)
    return text == "" or "Too Many Requests" in text or "<html>" in text


def clear_poisoned_crumb() -> None:
    """Drop yfinance's shared crumb when it holds an error page."""
    data = YfData()
    if _is_poisoned(getattr(data, "_crumb", None)):
        data._crumb = None
        logger.warning(
            "yfinance.crumb.cleared | the stored crumb was a rate-limit answer"
        )
