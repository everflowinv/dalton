"""Remember FMP requests that were just answered "no rows" or "outside your plan".

The free plan allows about 250 requests a day for the whole deployment, and an
open watchlist repeats the same request every minute. The key is the exact
request (key fingerprint, endpoint and parameters), so an empty answer for one
window or symbol never affects another. In process only: a restart asks again.
"""

from __future__ import annotations

from typing import Any

from src.data_client.ttl_cache import TtlCache

# request key -> the HTTP status of the answer: 402, or 200 for an empty list
_answers: TtlCache[int] = TtlCache(size=2048, ttl=60 * 60)


def remember(key: str, status: int, rows: Any) -> None:
    """Keep an empty list or a 402; every other answer or failure is asked again."""
    if status == 402 or (status == 200 and rows == []):
        _answers.put(key, status)


def recall(key: str, error: type[Exception]) -> list[Any] | None:
    """The remembered answer: ``[]``, a 402 raised as *error*, or ``None`` to ask FMP."""
    status = _answers.get(key)
    if status is None:
        return None
    if status == 402:
        raise error("FMP API request failed (402)", status_code=402)
    return []
