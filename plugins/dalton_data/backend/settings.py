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


VALID_MAIL_INGEST_BACKENDS: frozenset[str] = frozenset(
    {
        "legacy_gws",
        "shadow_compare",
        "shadow_compare_user_only",
        "feishu_user_only",
        "feishu_user_prod_plus_public_shadow",
        "feishu_mail",
        "legacy_gws_plus_feishu_public",
    }
)


def get_dalton_mail_ingest_backend() -> str:
    """Return the market-digest mail ingest backend channel (§4.1(2), §7.4).

    Defaults to ``legacy_gws`` when unset so production Gmail behavior remains
    unchanged until shadow compare or production cutover is explicitly configured.
    Any unknown non-empty value raises ``ValueError`` (fail closed).
    """
    raw = os.getenv("DALTON_MAIL_INGEST_BACKEND", "").strip().lower()
    if not raw:
        return "legacy_gws"
    if raw in VALID_MAIL_INGEST_BACKENDS:
        return raw
    raise ValueError(f"Unsupported DALTON_MAIL_INGEST_BACKEND value: {raw!r}")
