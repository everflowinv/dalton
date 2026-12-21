"""Everflow-only deployment env readers for `plugins/dalton_data/backend/`."""

from __future__ import annotations

import os
import uuid


def get_ai_finance_owner_user_id() -> str | None:
    """Return the operator user allowed to prepare AI-finance batches.

    ``DALTON_AI_FINANCE_OWNER_USER_ID`` must be one hyphenated UUID. Blank,
    malformed, and non-canonical values return None. There is no default user.
    """
    raw = os.getenv("DALTON_AI_FINANCE_OWNER_USER_ID", "").strip()
    if len(raw) != 36:
        return None
    try:
        parsed = uuid.UUID(raw)
    except (TypeError, ValueError, AttributeError):
        return None
    canonical = str(parsed)
    if canonical != raw.lower():
        return None
    return canonical


def get_market_digest_owner_user_id() -> str | None:
    """Return the operator user allowed to read prepared market-digest batches.

    ``DALTON_MARKET_DIGEST_OWNER_ID`` must be one hyphenated UUID. Blank,
    malformed, and non-canonical values return None. There is no default user.
    """
    raw = os.getenv("DALTON_MARKET_DIGEST_OWNER_ID", "").strip()
    if len(raw) != 36:
        return None
    try:
        parsed = uuid.UUID(raw)
    except (TypeError, ValueError, AttributeError):
        return None
    canonical = str(parsed)
    if canonical != raw.lower():
        return None
    return canonical
