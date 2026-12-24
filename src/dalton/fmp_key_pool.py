"""Which FMP key to use: the first in the saved list whose daily quota is not spent.

Redis quota markers are the record every worker shares. ``_exhausted`` is this
process's copy of the markers it has read or set, so the choice needs no Redis
call and still works while Redis is down. ``FMPClient`` already replaces a
client whose key is no longer the active one, so noting a key here is all a
switch takes. It only picks the key: whether a request may go out is still the
marker's say.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timezone

# key fingerprint -> when its quota resets
_exhausted: dict[str, datetime] = {}


def _fingerprint(key: str) -> str:
    from src.data_client.fmp.fmp_client import fmp_key_fingerprint

    return fmp_key_fingerprint(key)


def note_exhausted(key_fp: str, reset_at: datetime) -> None:
    _exhausted[key_fp] = reset_at


def _exhausted_until(key_fp: str) -> datetime | None:
    """When the key's quota resets, or ``None`` while it can be used."""
    reset_at = _exhausted.get(key_fp)
    if reset_at is not None and reset_at <= datetime.now(timezone.utc):
        del _exhausted[key_fp]
        return None
    return reset_at


def select_key(keys: Sequence[str]) -> str:
    """The first usable key; with every key spent, the one that resets first."""
    if not _exhausted or len(keys) < 2:
        return keys[0] if keys else ""
    resets = [(_exhausted_until(_fingerprint(key)), key) for key in keys]
    for reset_at, key in resets:
        if reset_at is None:
            return key
    return min(resets, key=lambda entry: entry[0])[1]


async def list_quota_reset(
    active_key: Callable[[], str], marker_reset: Callable[[str], Awaitable[datetime | None]]
) -> datetime | None:
    """When the saved list can be used again, or ``None`` while one of its keys can be."""
    # Reading a spent key's marker notes it, which moves ``active_key`` on; it stays put once all are spent.
    key = ""
    reset_at = None
    while key != (key := active_key()) and key:
        reset_at = await marker_reset(_fingerprint(key))
        if reset_at is None:
            return None
    return reset_at
