"""Slot names of a numbered key pool: ``X_API_KEY``, ``X_API_KEY_2``, ``X_API_KEY_3``…"""

from __future__ import annotations

import re

_POOL_RE_CACHE: dict[str, re.Pattern[str]] = {}


def pool_key_pattern(base_key: str) -> re.Pattern[str]:
    """Return the compiled regex matching ``base_key`` and ``base_key_k`` (``k >= 2``, no leading zero)."""
    pat = _POOL_RE_CACHE.get(base_key)
    if pat is None:
        pat = re.compile(rf"^{re.escape(base_key)}(?:_([2-9]|[1-9][0-9]+))?$")
        _POOL_RE_CACHE[base_key] = pat
    return pat


def pool_slot_key(base_key: str, slot: int) -> str:
    """Return the environment variable name for 1-indexed pool ``slot``."""
    if slot < 1:
        raise ValueError(f"Pool slot must be >= 1, got {slot!r}")
    return base_key if slot == 1 else f"{base_key}_{slot}"


def parse_pool_slot(base_key: str, name: str) -> int | None:
    """Return the 1-indexed slot number for ``name`` in ``base_key``'s pool, or ``None``."""
    if not isinstance(name, str):
        return None
    match = pool_key_pattern(base_key).fullmatch(name)
    if match is None:
        return None
    suffix = match.group(1)
    return 1 if suffix is None else int(suffix)


def is_pool_key(base_key: str, name: str) -> bool:
    """Return True iff ``name`` (stripped) is ``base_key`` or ``base_key_k`` (``k >= 2``)."""
    return isinstance(name, str) and pool_key_pattern(base_key).fullmatch(name.strip()) is not None


def pool_web_keys_for(base_key: str, max_slots: int) -> tuple[str, ...]:
    """Return ``(base_key, base_key_2, ..., base_key_{max_slots})``."""
    return tuple(pool_slot_key(base_key, i) for i in range(1, max_slots + 1))
