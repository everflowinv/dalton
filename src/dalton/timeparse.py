"""Shared ISO-8601 timestamp parsing helpers."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, overload


@overload
def ensure_utc(dt: datetime) -> datetime: ...


@overload
def ensure_utc(dt: None) -> None: ...


def ensure_utc(dt: datetime | None) -> datetime | None:
    """Return a UTC-aware ``datetime`` (treating naive values as UTC), or ``None``."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_iso_utc(raw: Any) -> datetime | None:
    """Parse an ISO-8601 string or ``datetime`` into a UTC-aware ``datetime``.

    - ``datetime`` values are converted to UTC (naive values are treated as UTC).
    - Strings are stripped; trailing ``Z`` is accepted as UTC; naive parsed
      values are treated as UTC and aware values are converted to UTC.
    - Empty values, non-strings (other than ``datetime``), and unparseable
      inputs return ``None``.
    """
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    return ensure_utc(dt)


# Abbreviations that name more than one venue's zone: CST is China, Taiwan and
# US Central, IST India and Israel, BST British Summer and Bangladesh.
_AMBIGUOUS_ZONES = frozenset({"CST", "IST", "BST"})


def zone_label(local: datetime) -> str:
    """The zone of an aware time as tool text prints it: ``HKT``, or ``UTC+8``
    where the abbreviation is ambiguous, numeric (``+08``) or missing."""
    abbrev = local.strftime("%Z")
    if abbrev and abbrev[0] not in "+-" and abbrev not in _AMBIGUOUS_ZONES:
        return abbrev
    minutes = int(local.utcoffset().total_seconds() // 60)
    hours, rest = divmod(abs(minutes), 60)
    return f"UTC{'-' if minutes < 0 else '+'}{hours}{f':{rest:02d}' if rest else ''}"
