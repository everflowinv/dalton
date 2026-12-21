"""Authorize a running market-digest execution to read its prepared batch.

The caller is the server identity. A report profile on the task is necessary
and not sufficient: the locked execution must belong to that same owner,
workspace, thread, and run, and it must still be running. This read does not
check delivery preferences and does not write.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
import math
import re
from typing import Any

from psycopg.rows import dict_row

from src.dalton.database.automation_execution_lock import (
    _clean_identity,
    _early_identity_code,
    check_execution_identity,
    lock_report_execution,
)
from src.dalton.database.automation_reports import (
    parse_report_profile,
)
from src.server.database.pool import get_db_connection

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_PERIOD_PROFILE = {"AM": "market-digest-am", "PM": "market-digest-pm"}
_MESSAGES = {
    "not_automation_run": "This turn is not a server-started automation run.",
    "invalid_execution": "Server run identity does not match a running automation execution.",
    "owner_mismatch": "Server run identity does not match this execution.",
    "workspace_mismatch": "Server run identity does not match this execution.",
    "thread_mismatch": "Server run identity does not match this execution.",
    "run_mismatch": "Server run identity does not match this execution.",
    "execution_not_running": "This automation execution is not running.",
    "profile_invalid": "This automation has no market-digest report profile.",
    "profile_mismatch": "This automation profile does not match the requested period.",
    "invalid_period": "period must be AM or PM.",
}


def _deny(code: str) -> dict[str, Any]:
    return {
        "ok": False,
        "code": code,
        "error": _MESSAGES.get(code, "This turn cannot read market-digest inputs."),
    }


def _within_completed_grace_window(
    row: Mapping[str, Any] | None,
    *,
    grace_seconds: float,
) -> bool:
    """Allow a bounded post-completion grace window using DB-computed ``completed_age_seconds``."""
    if row is None or grace_seconds <= 0:
        return False
    if str(row.get("status") or "").strip().lower() != "completed":
        return False
    age_raw = row.get("completed_age_seconds")
    if isinstance(age_raw, bool) or not isinstance(age_raw, (int, float, Decimal)):
        return False
    age = float(age_raw)
    if not math.isfinite(age):
        return False
    return age <= float(grace_seconds)


async def authorize_market_digest_execution(
    *,
    user_id: str,
    workspace_id: str,
    thread_id: str,
    run_id: str,
    automation_id: str,
    execution_id: str,
    period: str,
    completed_grace_seconds: float = 0.0,
    conn: Any = None,
) -> dict[str, Any]:
    """Return ``ok`` only for this running market-digest execution (or within ``completed_grace_seconds`` when opted in).

    Malformed ids are refused before any UUID cast. The transaction ends
    before this function returns.
    """
    if period not in _PERIOD_PROFILE:
        return _deny("invalid_period")
    identity = _clean_identity(
        user_id=user_id,
        workspace_id=workspace_id,
        thread_id=thread_id,
        run_id=run_id,
        automation_id=automation_id,
        execution_id=execution_id,
    )
    early = _early_identity_code(identity)
    if early:
        return _deny(early)
    if not _UUID_RE.fullmatch(identity["automation_id"]):
        return _deny("not_automation_run")
    missing_profile_ctx: dict[str, Any] | None = None
    async with get_db_connection(conn) as owned:
        async with owned.transaction():
            async with owned.cursor(row_factory=dict_row) as cur:
                row = await lock_report_execution(
                    cur,
                    identity["execution_id"],
                    for_update=False,
                )
                code = check_execution_identity(row, identity)
                if (
                    code == "execution_not_running"
                    and completed_grace_seconds > 0
                    and _within_completed_grace_window(
                        row,
                        grace_seconds=completed_grace_seconds,
                    )
                ):
                    code = None
                if code:
                    return _deny(code)
                assert row is not None
                parsed, profile_err = parse_report_profile(
                    row.get("metadata"), automation=row
                )
                if profile_err or parsed is None:
                    missing_profile_ctx = {
                        "owner_user_id": str(row.get("user_id") or "").strip(),
                        "automation_id": str(row.get("automation_id") or "").strip(),
                        "automation_name": row.get("name"),
                        "execution_id": str(
                            row.get("automation_execution_id")
                            or identity.get("execution_id")
                            or ""
                        ).strip(),
                    }
                else:
                    expected = _PERIOD_PROFILE[period]
                    if parsed.get("profile") != expected:
                        return _deny("profile_mismatch")
                    return {
                        "ok": True,
                        "code": "ok",
                        "profile": expected,
                        "period": period,
                    }

    if missing_profile_ctx is not None:
        try:
            from src.dalton.services.report_delivery import (
                handle_missing_report_profile_rejection,
            )

            await handle_missing_report_profile_rejection(**missing_profile_ctx, conn=conn)
        except Exception:
            pass
    return _deny("profile_invalid")


__all__ = [
    "authorize_market_digest_execution",
]
