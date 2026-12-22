"""Dalton workspace sharing permissions (Web UI & Chief of Staff channels) and team workspace listing.

Active only when Dalton multi-user auth is enabled and the caller is
a team member in the database roster.

External members (``get_user_tier == 'external'``, roster-fixed) are fully
isolated: they see no colleague workspace, and their own workspaces are private
to themselves only (no sharing switch, hidden from admins and colleagues alike).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from psycopg.rows import dict_row

from src.dalton.access_tiers import classify_owner_tier, get_user_tier, is_internal_tier
from src.dalton.auth import _verified_token_identity
from src.dalton.company_identity import is_company_system_user
from src.dalton.coverage.identity import is_historical_duplicate_workspace
from src.dalton.invites import (
    get_team_member_emails,
    is_team_member,
)
from src.dalton.settings import (
    is_dalton_local_auth_enabled,
    is_dalton_multiuser_auth_enabled,
    is_dalton_sharing_auth_enabled,
    is_dalton_supabase_auth_enabled as _default_is_dalton_supabase_auth_enabled,
)
from src.server.database import conversation as conv_db
from src.server.database import user as user_db
from src.server.database import workspace as ws_db
from src.server.database.home_workspace import (
    is_home_id,
    is_home_row,
    is_home_stand_in_id,
    is_home_stand_in_row,
    is_reserved_row,
)
from src.server.database.pool import get_db_connection
from src.server.utils import api as auth_api

is_dalton_supabase_auth_enabled = _default_is_dalton_supabase_auth_enabled


def _multiuser_auth_enabled() -> bool:
    """Return True when Dalton multi-user auth (`supabase` or `local`) is active."""
    if is_dalton_supabase_auth_enabled is not _default_is_dalton_supabase_auth_enabled:
        return bool(is_dalton_supabase_auth_enabled()) or is_dalton_local_auth_enabled()
    return is_dalton_multiuser_auth_enabled()


def _sharing_auth_enabled() -> bool:
    """Colleague workspace sharing gate: requires CapabilityId.COLLEAGUE_SHARING + sharing auth."""
    from src.dalton.capabilities import CapabilityId, has_capability

    if not has_capability(CapabilityId.COLLEAGUE_SHARING):
        return False
    if is_dalton_supabase_auth_enabled is not _default_is_dalton_supabase_auth_enabled:
        return bool(is_dalton_supabase_auth_enabled())
    return is_dalton_sharing_auth_enabled()


logger = logging.getLogger(__name__)

# Workspace config key a member-removal transfer sets on the member's former Home
# (``member_transfer_sql.transfer_member_data``): it stays private to its new
# owner on every colleague path, as Home is.
FORMER_HOME_KEY = "former_home"


def is_former_home_row(workspace: Mapping[str, Any] | None) -> bool:
    """Whether ``workspace`` is a member's former Home handed to an admin."""
    config = (workspace or {}).get("config")
    return isinstance(config, Mapping) and bool(config.get(FORMER_HOME_KEY))

VALID_ACCESS_LEVELS: frozenset[str] = frozenset({"rw", "ro", "hidden"})
VALID_NEEDS: frozenset[str] = frozenset({"read", "write"})

DEFAULT_SHARED: bool = False
DEFAULT_COS_ACCESS: str = "hidden"
DEFAULT_WEB_ACCESS: str = "hidden"

# Tracking on an external member's workspace stays under the owner's control:
# other members, admins included, may read it but never change it.
EXTERNAL_OWNED_ADMIN_WRITE_FORBIDDEN_DETAIL = "外部成员工作区的跟踪设置只能由本人修改"

COLLEAGUE_ACCESS_REVOKED_CODE = "colleague_access_revoked"

# Dedup sets this around `require_workspace_access` after already verifying the
# caller is internal/admin, so a transient `get_user_tier` lookup failure
# default ('external') surfaces as 503 instead of a silent 404.
_raise_on_caller_tier_external: ContextVar[bool] = ContextVar(
    "_raise_on_caller_tier_external", default=False
)


class ColleagueAccessRevokedError(PermissionError):
    """Raised when a colleague's write access to a workspace has been revoked."""

    def __init__(
        self,
        message: str = "Workspace write access has been revoked by the owner.",
    ) -> None:
        super().__init__(message)
        self.code = COLLEAGUE_ACCESS_REVOKED_CODE
        self.message = message



class OwnerTierUnavailable(HTTPException):
    """404 to the caller, like any hidden workspace, when the owner's tier cannot be read.

    A distinct type so an internal caller holding a binding on record (personal coverage)
    can tell a failed lookup from a confirmed denial; HTTP clients still see a plain 404."""

    def __init__(self) -> None:
        super().__init__(status_code=404, detail="Workspace not found")


def _classify_owner_row_tier(owner_id: str | None, owner_email: Any) -> str:
    """Classify a workspace owner via the unified DB-backed ``classify_owner_tier_sync``."""
    from src.dalton.access_tiers import classify_owner_tier_sync

    return classify_owner_tier_sync(owner_id, owner_email)


def is_internal_team_owner(
    owner_id: str | None,
    owner_email: Any,
    *,
    local_internal_user_ids: set[str] | None = None,
) -> bool:
    """Return True when ``owner_id``/``owner_email`` belongs to the internal team.

    Shared by lock-free company dedup (Phase 1) and locked workspace-create
    recheck (Phase 2) so both apply the exact same internal-colleague rule:
    - In multi-user auth modes, delegates to ``_classify_owner_row_tier``
      (``dalton_user_roles`` ``admin`` / ``internal`` rows only — never
      ``dalton_members``, which also holds invited external members).
    - In local auth mode, when ``local_internal_user_ids`` is pre-loaded from
      ``dalton_user_roles`` on the active transaction cursor, classifies with
      that set and the same ``is_company_system_user`` exclusion so an async
      savepoint never opens a second connection; otherwise delegates to
      ``_classify_owner_row_tier``.
    """
    if local_internal_user_ids is not None:
        uid = str(owner_id or "").strip()
        if not uid or is_company_system_user(uid):
            return False
        return uid in local_internal_user_ids
    tier = _classify_owner_row_tier(owner_id, owner_email)
    return tier in ("admin", "internal")


def _display_name(name: str | None, email: str | None) -> str:
    """Resolve display name from user row name or email local-part."""
    cleaned_name = (name or "").strip()
    if cleaned_name:
        return cleaned_name
    cleaned_email = (email or "").strip()
    if "@" in cleaned_email:
        return cleaned_email.split("@", 1)[0]
    return cleaned_email or "Teammate"


def can_edit_workspace_sharing(
    workspace: Mapping[str, Any] | None,
    user_id: str | None,
) -> bool:
    """Return True when ``user_id`` is the workspace owner or a configured PM (and workspace is not Home)."""
    if not workspace:
        return False
    uid = (user_id or "").strip()
    if not uid:
        return False
    if (
        is_reserved_row(workspace)
        or bool(workspace.get("is_home"))
        or is_former_home_row(workspace)
        or workspace.get("status") in ("unbound", "deleted")
    ):
        return False
    owner_id = str(workspace.get("user_id") or "").strip()
    if is_company_system_user(uid) or is_company_system_user(owner_id):
        return False
    if owner_id and uid == owner_id:
        return True
    from src.dalton.access_tiers import is_admin_user_sync

    return is_admin_user_sync(uid, include_config_defaults=True)


def _sharing_payload_from_row(
    workspace_id: str,
    row: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Build sharing payload strictly from the single ``shared`` boolean column.

    Legacy ``cos_access`` / ``web_access`` keys are derived from ``shared``
    (``'rw'`` when shared, ``'hidden'`` when not) so existing API consumers
    work until the single-switch UI lands.
    """
    if not row:
        return {
            "workspace_id": workspace_id,
            "shared": DEFAULT_SHARED,
            "cos_access": DEFAULT_COS_ACCESS,
            "web_access": DEFAULT_WEB_ACCESS,
            "updated_by": None,
            "updated_at": None,
        }
    shared = bool(row.get("shared", DEFAULT_SHARED))
    level = "rw" if shared else "hidden"
    updated_at = row.get("updated_at")
    return {
        "workspace_id": str(row.get("workspace_id") or workspace_id),
        "shared": shared,
        "cos_access": level,
        "web_access": level,
        "updated_by": row.get("updated_by"),
        "updated_at": (
            updated_at.isoformat()
            if hasattr(updated_at, "isoformat")
            else updated_at
        ),
    }


async def get_workspace_sharing(
    workspace_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any]:
    """Fetch ``shared`` (plus derived legacy keys) from ``dalton_workspace_sharing``.

    Missing row returns ``shared=False`` (``cos_access='hidden'``, ``web_access='hidden'``).
    """
    cleaned_ws = str(workspace_id or "").strip()
    if not cleaned_ws:
        return _sharing_payload_from_row("", None)

    try:
        async with get_db_connection(conn) as owned_conn:
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT workspace_id, shared, updated_by, updated_at
                    FROM dalton_workspace_sharing
                    WHERE workspace_id = %s
                    """,
                    (cleaned_ws,),
                )
                row = await cur.fetchone()
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Failed to read dalton_workspace_sharing for workspace_id=%s: %s",
            cleaned_ws,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail="Workspace sharing settings unavailable",
        ) from exc

    return _sharing_payload_from_row(cleaned_ws, row)


async def get_workspaces_sharing_batch(
    workspace_ids: Iterable[str],
    *,
    conn: Any = None,
) -> dict[str, dict[str, Any]]:
    """Batch-fetch ``dalton_workspace_sharing.shared`` for multiple workspaces in one query.

    Missing rows default to ``shared=False`` (identical to :func:`get_workspace_sharing`).
    """
    unique_ids = sorted({str(wid or "").strip() for wid in workspace_ids if str(wid or "").strip()})
    if not unique_ids:
        return {}

    result: dict[str, dict[str, Any]] = {
        wid: _sharing_payload_from_row(wid, None)
        for wid in unique_ids
    }

    try:
        async with get_db_connection(conn) as owned_conn:
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT workspace_id::text AS workspace_id, shared, updated_by, updated_at
                    FROM dalton_workspace_sharing
                    WHERE workspace_id = ANY(%s::uuid[])
                    """,
                    (unique_ids,),
                )
                rows = await cur.fetchall()
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Failed to batch-read dalton_workspace_sharing (%d workspaces): %s",
            len(unique_ids),
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail="Workspace sharing settings unavailable",
        ) from exc

    for row in rows or []:
        wid = str(row.get("workspace_id") or "").strip()
        if not wid:
            continue
        result[wid] = _sharing_payload_from_row(wid, row)
    return result


async def upsert_workspace_sharing(
    workspace_id: str,
    *,
    shared: bool | None = None,
    cos_access: str | None = None,
    web_access: str | None = None,
    updated_by: str,
) -> dict[str, Any]:
    """Insert or update ``dalton_workspace_sharing`` with dual-write to legacy columns.

    Accepts either ``shared`` (preferred) or legacy ``web_access`` / ``cos_access``.
    Writes ``shared`` plus ``web_access = 'rw'|'hidden'`` and ``cos_access = 'rw'|'hidden'``
    so rollback to the previous release keeps sharing scope consistent.
    """
    cleaned_ws = str(workspace_id or "").strip()
    if not cleaned_ws:
        raise HTTPException(status_code=400, detail="workspace_id is required")

    if shared is None and cos_access is None and web_access is None:
        raise HTTPException(
            status_code=400,
            detail="At least one of shared, web_access, or cos_access must be provided",
        )

    cleaned_cos: str | None = None
    if cos_access is not None:
        cleaned_cos = str(cos_access).strip().lower()
        if cleaned_cos not in VALID_ACCESS_LEVELS:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid cos_access '{cos_access}'; must be one of rw, ro, hidden",
            )

    cleaned_web: str | None = None
    if web_access is not None:
        cleaned_web = str(web_access).strip().lower()
        if cleaned_web not in VALID_ACCESS_LEVELS:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid web_access '{web_access}'; must be one of rw, ro, hidden",
            )

    if shared is not None:
        eff_shared = bool(shared)
    elif cleaned_web is not None:
        eff_shared = cleaned_web == "rw"
    else:
        eff_shared = cleaned_cos == "rw"

    dual_level = "rw" if eff_shared else "hidden"
    cleaned_updated_by = (updated_by or "").strip() or None

    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    WITH ins AS (
                        INSERT INTO dalton_workspace_sharing (
                            workspace_id, cos_access, web_access, shared, updated_by, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, NOW())
                        ON CONFLICT (workspace_id) DO UPDATE SET
                            cos_access = EXCLUDED.cos_access,
                            web_access = EXCLUDED.web_access,
                            shared = EXCLUDED.shared,
                            updated_by = EXCLUDED.updated_by,
                            updated_at = NOW()
                        RETURNING workspace_id, shared, updated_by, updated_at
                    ),
                    locked_ws AS (
                        SELECT w.workspace_id
                        FROM workspaces w
                        JOIN ins ON w.workspace_id = ins.workspace_id
                        FOR UPDATE
                    )
                    SELECT ins.workspace_id, ins.shared, ins.updated_by, ins.updated_at
                    FROM ins
                    LEFT JOIN locked_ws ON TRUE
                    """,
                    (
                        cleaned_ws,
                        dual_level,
                        dual_level,
                        eff_shared,
                        cleaned_updated_by,
                    ),
                )
                row = await cur.fetchone()

    if not row:
        return {
            "workspace_id": cleaned_ws,
            "shared": eff_shared,
            "cos_access": dual_level,
            "web_access": dual_level,
            "updated_by": cleaned_updated_by,
            "updated_at": None,
        }

    return _sharing_payload_from_row(cleaned_ws, row)


async def get_user_cos_sharing(
    user_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any]:
    """Fetch user-level Chief of Staff sharing setting from ``dalton_user_sharing``.

    Defaults to ``cos_rw_enabled=True`` (``cos_access='rw'``) when no row exists.
    """
    cleaned_uid = str(user_id or "").strip()
    default_row: dict[str, Any] = {
        "user_id": cleaned_uid,
        "cos_rw_enabled": True,
        "cos_access": "rw",
        "updated_at": None,
    }
    if not cleaned_uid:
        return default_row

    try:
        async with get_db_connection(conn) as owned_conn:
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT user_id, cos_rw_enabled, updated_at
                    FROM dalton_user_sharing
                    WHERE user_id = %s
                    """,
                    (cleaned_uid,),
                )
                row = await cur.fetchone()
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Failed to read dalton_user_sharing for user_id=%s: %s",
            cleaned_uid,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail="User sharing settings unavailable",
        ) from exc

    if not row:
        return default_row

    cos_rw = bool(row.get("cos_rw_enabled", True))
    updated_at = row.get("updated_at")
    return {
        "user_id": str(row.get("user_id") or cleaned_uid),
        "cos_rw_enabled": cos_rw,
        "cos_access": "rw" if cos_rw else "hidden",
        "updated_at": (
            updated_at.isoformat()
            if hasattr(updated_at, "isoformat")
            else updated_at
        ),
    }


async def upsert_user_cos_sharing(
    user_id: str,
    *,
    cos_rw_enabled: bool,
    conn: Any = None,
) -> dict[str, Any]:
    """Upsert ``dalton_user_sharing`` while locking the user's workspaces ``FOR UPDATE``."""
    cleaned_uid = str(user_id or "").strip()
    if not cleaned_uid:
        raise HTTPException(status_code=400, detail="user_id is required")

    cos_rw = bool(cos_rw_enabled)
    async with get_db_connection(conn) as owned_conn:
        async with owned_conn.transaction():
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT workspace_id
                    FROM workspaces
                    WHERE user_id = %s
                      AND status != 'deleted'
                    ORDER BY created_at, workspace_id
                    FOR UPDATE
                    """,
                    (cleaned_uid,),
                )
                await cur.execute(
                    """
                    INSERT INTO dalton_user_sharing (
                        user_id, cos_rw_enabled, updated_at
                    )
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (user_id) DO UPDATE SET
                        cos_rw_enabled = EXCLUDED.cos_rw_enabled,
                        updated_at = NOW()
                    RETURNING user_id, cos_rw_enabled, updated_at
                    """,
                    (cleaned_uid, cos_rw),
                )
                row = await cur.fetchone()

    if not row:
        return {
            "user_id": cleaned_uid,
            "cos_rw_enabled": cos_rw,
            "cos_access": "rw" if cos_rw else "hidden",
            "updated_at": None,
        }

    saved_rw = bool(row.get("cos_rw_enabled", cos_rw))
    updated_at = row.get("updated_at")
    return {
        "user_id": str(row.get("user_id") or cleaned_uid),
        "cos_rw_enabled": saved_rw,
        "cos_access": "rw" if saved_rw else "hidden",
        "updated_at": (
            updated_at.isoformat()
            if hasattr(updated_at, "isoformat")
            else updated_at
        ),
    }


def can_edit_workspace_settings(
    workspace: Mapping[str, Any] | None,
    user_id: str | None,
    *,
    owner_external: bool = False,
) -> bool:
    """Return True only when ``user_id`` is the internal workspace owner (and workspace is not Home)."""
    if not workspace or owner_external:
        return False
    uid = (user_id or "").strip()
    if not uid:
        return False
    if (
        is_reserved_row(workspace)
        or bool(workspace.get("is_home"))
        or workspace.get("status") in ("unbound", "deleted")
    ):
        return False
    owner_id = str(workspace.get("user_id") or "").strip()
    return bool(owner_id and uid == owner_id)


async def get_workspace_settings(
    workspace_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any]:
    """Fetch ``(team_memory_enabled, updated_by, updated_at)`` from ``dalton_workspace_settings``.

    Missing row returns the default policy: ``team_memory_enabled=False``.
    """
    cleaned_ws = str(workspace_id or "").strip()
    default_row: dict[str, Any] = {
        "workspace_id": cleaned_ws,
        "team_memory_enabled": False,
        "updated_by": None,
        "updated_at": None,
    }
    if not cleaned_ws:
        return default_row

    try:
        async with get_db_connection(conn) as owned_conn:
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT workspace_id, team_memory_enabled, updated_by, updated_at
                    FROM dalton_workspace_settings
                    WHERE workspace_id = %s
                    """,
                    (cleaned_ws,),
                )
                row = await cur.fetchone()
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Failed to read dalton_workspace_settings for workspace_id=%s: %s",
            cleaned_ws,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail="Workspace settings unavailable",
        ) from exc

    if not row:
        return default_row

    updated_at = row.get("updated_at")
    return {
        "workspace_id": str(row.get("workspace_id") or cleaned_ws),
        "team_memory_enabled": bool(row.get("team_memory_enabled", False)),
        "updated_by": row.get("updated_by"),
        "updated_at": (
            updated_at.isoformat()
            if hasattr(updated_at, "isoformat")
            else updated_at
        ),
    }


async def upsert_workspace_settings(
    workspace_id: str,
    *,
    team_memory_enabled: bool,
    updated_by: str,
    conn: Any = None,
) -> dict[str, Any]:
    """Insert or update ``dalton_workspace_settings`` for ``workspace_id``."""
    cleaned_ws = str(workspace_id or "").strip()
    if not cleaned_ws:
        raise HTTPException(status_code=400, detail="workspace_id is required")

    enabled = bool(team_memory_enabled)
    cleaned_updated_by = (updated_by or "").strip() or None

    async with get_db_connection(conn) as owned_conn:
        async with owned_conn.transaction():
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    WITH ins AS (
                        INSERT INTO dalton_workspace_settings (
                            workspace_id, team_memory_enabled, updated_by, updated_at
                        )
                        VALUES (%s, %s, %s, NOW())
                        ON CONFLICT (workspace_id) DO UPDATE SET
                            team_memory_enabled = EXCLUDED.team_memory_enabled,
                            updated_by = EXCLUDED.updated_by,
                            updated_at = NOW()
                        RETURNING workspace_id, team_memory_enabled, updated_by, updated_at
                    ),
                    locked_ws AS (
                        SELECT w.workspace_id
                        FROM workspaces w
                        JOIN ins ON w.workspace_id = ins.workspace_id
                        FOR UPDATE
                    )
                    SELECT ins.workspace_id, ins.team_memory_enabled, ins.updated_by, ins.updated_at
                    FROM ins
                    LEFT JOIN locked_ws ON TRUE
                    """,
                    (
                        cleaned_ws,
                        enabled,
                        cleaned_updated_by,
                    ),
                )
                row = await cur.fetchone()

    if not row:
        return {
            "workspace_id": cleaned_ws,
            "team_memory_enabled": enabled,
            "updated_by": cleaned_updated_by,
            "updated_at": None,
        }

    updated_at = row.get("updated_at")
    return {
        "workspace_id": str(row.get("workspace_id") or cleaned_ws),
        "team_memory_enabled": bool(row.get("team_memory_enabled", enabled)),
        "updated_by": row.get("updated_by"),
        "updated_at": (
            updated_at.isoformat()
            if hasattr(updated_at, "isoformat")
            else updated_at
        ),
    }


async def get_user_team_memory_settings(
    user_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any]:
    """Fetch user-level Home Team Memory setting from ``dalton_user_settings``.

    Defaults to ``home_team_memory_enabled=False`` when no row exists.
    """
    cleaned_uid = str(user_id or "").strip()
    default_row: dict[str, Any] = {
        "user_id": cleaned_uid,
        "home_team_memory_enabled": False,
        "updated_at": None,
    }
    if not cleaned_uid:
        return default_row

    try:
        async with get_db_connection(conn) as owned_conn:
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT user_id, home_team_memory_enabled, updated_at
                    FROM dalton_user_settings
                    WHERE user_id = %s
                    """,
                    (cleaned_uid,),
                )
                row = await cur.fetchone()
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Failed to read dalton_user_settings for user_id=%s: %s",
            cleaned_uid,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail="User settings unavailable",
        ) from exc

    if not row:
        return default_row

    enabled = bool(row.get("home_team_memory_enabled", False))
    updated_at = row.get("updated_at")
    return {
        "user_id": str(row.get("user_id") or cleaned_uid),
        "home_team_memory_enabled": enabled,
        "updated_at": (
            updated_at.isoformat()
            if hasattr(updated_at, "isoformat")
            else updated_at
        ),
    }


async def upsert_user_team_memory_settings(
    user_id: str,
    *,
    home_team_memory_enabled: bool,
    conn: Any = None,
) -> dict[str, Any]:
    """Upsert ``dalton_user_settings`` for ``user_id``."""
    cleaned_uid = str(user_id or "").strip()
    if not cleaned_uid:
        raise HTTPException(status_code=400, detail="user_id is required")

    enabled = bool(home_team_memory_enabled)
    async with get_db_connection(conn) as owned_conn:
        async with owned_conn.transaction():
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    INSERT INTO dalton_user_settings (
                        user_id, home_team_memory_enabled, updated_at
                    )
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (user_id) DO UPDATE SET
                        home_team_memory_enabled = EXCLUDED.home_team_memory_enabled,
                        updated_at = NOW()
                    RETURNING user_id, home_team_memory_enabled, updated_at
                    """,
                    (cleaned_uid, enabled),
                )
                row = await cur.fetchone()

    if not row:
        return {
            "user_id": cleaned_uid,
            "home_team_memory_enabled": enabled,
            "updated_at": None,
        }

    saved = bool(row.get("home_team_memory_enabled", enabled))
    updated_at = row.get("updated_at")
    return {
        "user_id": str(row.get("user_id") or cleaned_uid),
        "home_team_memory_enabled": saved,
        "updated_at": (
            updated_at.isoformat()
            if hasattr(updated_at, "isoformat")
            else updated_at
        ),
    }


async def resolve_turn_team_memory_enabled(
    *,
    role: str,
    workspace_id: str | None = None,
    user_id: str | None = None,
    user_tier: str | None = None,
    conn: Any = None,
) -> bool:
    """Resolve whether Team Memory (``conversation_search``) is enabled for this turn.

    Reads directly from PostgreSQL once at turn start with no process-local cache:
    - Deployment capability ``CapabilityId.CONVERSATION_ARCHIVE`` must be enabled.
    - External members (``user_tier == 'external'``) always get False.
    - ``chief_of_staff`` (Home) turns read ``dalton_user_settings.home_team_memory_enabled`` for ``user_id``.
    - Workspace turns (including colleague-dispatch turns) read
      ``dalton_workspace_settings.team_memory_enabled`` for ``workspace_id``.
    - Missing row or DB unavailability fails closed to False.
    """
    from src.dalton.capabilities import CapabilityId, has_capability

    if not has_capability(CapabilityId.CONVERSATION_ARCHIVE):
        return False
    if user_tier is not None and not is_internal_tier(user_tier):
        return False

    normalized_role = (role or "").strip().lower()
    try:
        if normalized_role == "chief_of_staff":
            cleaned_uid = str(user_id or "").strip()
            if not cleaned_uid:
                return False
            row = await get_user_team_memory_settings(cleaned_uid, conn=conn)
            return bool(row.get("home_team_memory_enabled", False))

        cleaned_ws = str(workspace_id or "").strip()
        if not cleaned_ws:
            return False
        row = await get_workspace_settings(cleaned_ws, conn=conn)
        return bool(row.get("team_memory_enabled", False))
    except Exception as exc:
        logger.debug(
            "Failed to resolve turn team_memory_enabled (role=%s, workspace_id=%s, user_id=%s): %s",
            normalized_role,
            workspace_id,
            user_id,
            exc,
        )
        return False


async def require_team_reader(user_id: str | None, *, conn: Any = None) -> str:
    """Verify caller is authenticated and a team member when Dalton multi-user auth is on.

    Raises:
        HTTPException(401): Missing or empty user_id.
        HTTPException(403): Caller is not a team member in PostgreSQL roster tables.
        HTTPException(503): Database unavailable while verifying membership.
    """
    uid = (user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    if is_dalton_local_auth_enabled():
        from src.dalton.access_tiers import check_team_member_status_live

        status = (
            await check_team_member_status_live(uid, conn=conn)
            if conn is not None
            else await check_team_member_status_live(uid)
        )
        if status == "active":
            return uid
        if status == "lookup_error":
            raise HTTPException(
                status_code=503, detail="Team reader verification unavailable"
            )
        raise HTTPException(status_code=403, detail="Forbidden")

    if not is_dalton_supabase_auth_enabled():
        return uid

    verified = _verified_token_identity.get()
    verified_email: str | None = None
    if verified is not None and verified[0] == uid:
        verified_email = (verified[1] or "").strip().lower() or None

    from src.dalton.access_tiers import check_team_member_status_live

    status = (
        await check_team_member_status_live(uid, email=verified_email, conn=conn)
        if conn is not None
        else await check_team_member_status_live(uid, email=verified_email)
    )
    if status == "active":
        return uid
    if status == "lookup_error":
        raise HTTPException(
            status_code=503, detail="Team reader verification unavailable"
        )
    if verified_email and (
        await is_team_member(verified_email, conn=conn)
        if conn is not None
        else await is_team_member(verified_email)
    ):
        return uid
    raise HTTPException(status_code=403, detail="Forbidden")


async def _is_home_stand_in_workspace(
    ws: dict[str, Any] | None,
    *,
    fetch_if_missing_config: bool,
    conn: Any = None,
) -> bool:
    """Return True if ``ws`` is a Home stand-in workspace.

    When a caller passes a partial workspace dict omitting ``config``, fetches
    the full row from the database instead of assuming it is not a stand-in.
    If the DB row no longer exists (``None``), raises HTTP 404 matching a
    missing workspace rather than authorizing with the stale caller dict.
    """
    if not ws:
        return False
    if is_home_stand_in_row(ws):
        return True
    if is_home_stand_in_id(ws.get("user_id"), ws.get("workspace_id")):
        return True
    if fetch_if_missing_config and "config" not in ws:
        ws_id_str = str(ws.get("workspace_id") or "").strip()
        if ws_id_str:
            try:
                fetched = (
                    await ws_db.get_workspace(ws_id_str, conn=conn)
                    if conn is not None
                    else await ws_db.get_workspace(ws_id_str)
                )
            except HTTPException:
                raise
            except Exception as exc:
                logger.error(
                    "Failed to fetch workspace %s for stand-in check: %s",
                    ws_id_str,
                    exc,
                )
                raise HTTPException(
                    status_code=503,
                    detail="Workspace access verification unavailable",
                ) from exc
            if fetched is None:
                raise HTTPException(status_code=404, detail="Workspace not found")
            if is_home_stand_in_row(fetched) or is_home_stand_in_id(
                fetched.get("user_id"), fetched.get("workspace_id")
            ):
                return True
    return False


async def _guard_thread_not_foreign_home_stand_in(
    thread_id: str,
    uid: str,
    *,
    workspace_id: str | dict[str, Any] | None = None,
    workspace_owner_id: str | None = None,
    meta: dict[str, Any] | None = None,
    conn: Any = None,
) -> None:
    """Refuse (404 Thread not found) if ``thread_id`` lives in another user's Home or Home stand-in workspace.

    Enforced before thread-initiator fast paths whether colleague sharing is
    enabled or disabled.
    """
    ws_owner = str(
        workspace_owner_id
        or (meta or {}).get("workspace_owner_id")
        or (
            workspace_id.get("user_id")
            if isinstance(workspace_id, dict)
            else ""
        )
        or ""
    ).strip()
    ws_ref = (
        workspace_id
        if workspace_id is not None
        else (meta or {}).get("workspace_id")
    )
    if ws_owner and ws_owner == uid:
        return
    if ws_ref is None or not ws_owner:
        if meta is None:
            meta = (
                await conv_db.get_thread_auth_meta(thread_id, conn=conn)
                if conn is not None
                else await conv_db.get_thread_auth_meta(thread_id)
            )
        if meta is None:
            raise HTTPException(status_code=404, detail="Thread not found")
        if ws_ref is None:
            ws_ref = meta.get("workspace_id")
        if not ws_owner:
            ws_owner = str(meta.get("workspace_owner_id") or "").strip()
    if ws_owner and ws_owner == uid:
        return
    ws_obj = await _resolve_thread_workspace_for_guard(
        ws_ref, conn=conn, include_deleted=True
    )
    ws_id_for_check = (
        str(ws_obj.get("workspace_id") or "")
        if ws_obj
        else (
            str(ws_ref.get("workspace_id") or "")
            if isinstance(ws_ref, dict)
            else str(ws_ref or "")
        )
    )
    ws_owner_for_check = str(
        (ws_obj.get("user_id") if ws_obj else None) or ws_owner or ""
    ).strip()
    if ws_owner_for_check != uid:
        if (ws_obj and is_home_stand_in_row(ws_obj)) or is_home_stand_in_id(
            ws_owner_for_check, ws_id_for_check
        ):
            raise HTTPException(status_code=404, detail="Thread not found")
        if (
            ws_obj
            and (is_home_row(ws_obj) or bool(ws_obj.get("is_home")))
        ) or is_home_id(ws_owner_for_check, ws_id_for_check):
            if _multiuser_auth_enabled():
                owner_tier = (
                    await classify_owner_tier(ws_owner_for_check, conn=conn)
                    if conn is not None
                    else await classify_owner_tier(ws_owner_for_check)
                )
                if owner_tier in ("external", "unknown"):
                    raise HTTPException(status_code=404, detail="Thread not found")
            raise HTTPException(status_code=403, detail="Forbidden")


async def _resolve_thread_workspace_for_guard(
    resolved_workspace_id: str | dict[str, Any] | None,
    *,
    conn: Any = None,
    include_deleted: bool = False,
) -> dict[str, Any] | None:
    """Load the full workspace row (with ``config``) for thread-access guards."""
    if isinstance(resolved_workspace_id, dict):
        if "config" in resolved_workspace_id:
            return resolved_workspace_id
        ws_id_str = str(resolved_workspace_id.get("workspace_id") or "").strip()
        if not ws_id_str:
            return resolved_workspace_id
    else:
        ws_id_str = str(resolved_workspace_id or "").strip()
        if not ws_id_str:
            return None
    kwargs: dict[str, Any] = {}
    if conn is not None:
        kwargs["conn"] = conn
    if include_deleted:
        kwargs["include_deleted"] = True
    try:
        return await ws_db.get_workspace(ws_id_str, **kwargs)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Failed to fetch workspace %s for thread guard: %s",
            ws_id_str,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail="Workspace access verification unavailable",
        ) from exc



async def batch_check_team_readers(
    user_ids: Iterable[str],
    *,
    conn: Any = None,
) -> set[str]:
    """Batch-verify which ``user_ids`` satisfy :func:`require_team_reader` in one query.

    Avoids per-owner N+1 user/membership queries when evaluating workspace write access
    across a list of coverage units.
    """
    unique_ids = sorted({str(u or "").strip() for u in user_ids if str(u or "").strip()})
    if not unique_ids:
        return set()

    if is_dalton_local_auth_enabled():
        from src.dalton.auth.roles import get_user_roles_batch

        roles = (
            await get_user_roles_batch(unique_ids, conn=conn)
            if conn is not None
            else await get_user_roles_batch(unique_ids)
        )
        return {uid for uid, role in roles.items() if role is not None}

    if not is_dalton_supabase_auth_enabled():
        return set(unique_ids)

    try:
        async with get_db_connection(conn) as owned_conn:
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT
                        u.user_id,
                        (r.user_id IS NOT NULL) AS has_role,
                        EXISTS (
                            SELECT 1 FROM dalton_members dm
                            WHERE LOWER(BTRIM(dm.email)) = LOWER(BTRIM(COALESCE(u.email, '')))
                              AND BTRIM(COALESCE(u.email, '')) <> ''
                        ) AS in_members
                    FROM users u
                    LEFT JOIN dalton_user_roles r ON r.user_id = u.user_id
                    WHERE u.user_id = ANY(%s::text[])
                    """,
                    (unique_ids,),
                )
                rows = await cur.fetchall()
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to batch-verify team readers (%d users): %s", len(unique_ids), exc)
        raise HTTPException(
            status_code=503, detail="Team reader verification unavailable"
        ) from exc

    valid: set[str] = set()
    for row in rows or []:
        uid = str(row.get("user_id") or "").strip()
        if uid and (bool(row.get("has_role")) or bool(row.get("in_members"))):
            valid.add(uid)
    return valid


async def require_workspace_access(
    workspace_id: str | dict[str, Any] | None,
    user_id: str | None,
    *,
    workspace: dict[str, Any] | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Single canonical Dalton workspace admission rule.

    - Owner always has full read/write access (except deleted workspaces).
    - When ``_sharing_auth_enabled()`` is False, enforces strict owner check
      (with Home stand-in returning 404 to non-owners).
    - External members (``caller_tier == 'external'``) get 404 on every foreign
      workspace.
    - External-owned workspaces (``owner_tier == 'external'``) have no sharing
      switch and return 404 to every non-owner (admins included).
    - Unresolvable owner tier (``unknown``) returns 404 (``OwnerTierUnavailable``).
    - Home stand-ins return 404 to non-owners; ``Home``, ``former_home``,
      ``unbound``, and ``deleted`` workspaces return 403 to internal non-owners.
    - Internal non-``Home`` workspaces admit non-owner active internal/admin
      members (including thread creators) if and only if ``shared = TRUE``;
      otherwise 404. Read and write share the same rule (no read-only tier).
    """
    uid = (user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    caller_passed_dict = False
    ws: dict[str, Any] | None
    if isinstance(workspace_id, dict):
        ws = workspace_id
        caller_passed_dict = True
    elif workspace is not None:
        ws = workspace
        caller_passed_dict = True
    elif workspace_id:
        ws_id_str = str(workspace_id).strip()
        if not ws_id_str or ws_id_str.lower() == "home":
            raise HTTPException(status_code=403, detail="Forbidden")
        try:
            ws = (
                await ws_db.get_workspace(ws_id_str, conn=conn)
                if conn is not None
                else await ws_db.get_workspace(ws_id_str)
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("Failed to fetch workspace %s: %s", ws_id_str, exc)
            raise HTTPException(
                status_code=503, detail="Workspace access verification unavailable"
            ) from exc
    else:
        ws = None

    if not ws:
        raise HTTPException(status_code=404, detail="Workspace not found")

    owner_id = str(ws.get("user_id") or "").strip()

    if not _sharing_auth_enabled():
        if owner_id != uid and await _is_home_stand_in_workspace(
            ws, fetch_if_missing_config=caller_passed_dict, conn=conn
        ):
            raise HTTPException(status_code=404, detail="Workspace not found")
        auth_api.require_workspace_owner(ws, user_id=uid)
        return ws

    if not owner_id:
        raise HTTPException(status_code=403, detail="Forbidden")

    if conn is not None:
        await require_team_reader(uid, conn=conn)
    else:
        await require_team_reader(uid)

    if owner_id == uid:
        if ws.get("status") == "deleted":
            raise HTTPException(status_code=404, detail="Workspace not found")
        return ws

    # External-member isolation, decided before Home / owner membership / sharing.
    caller_tier = (
        await get_user_tier(uid, conn=conn)
        if conn is not None
        else await get_user_tier(uid)
    )
    if caller_tier == "external":
        if _raise_on_caller_tier_external.get():
            raise HTTPException(
                status_code=503,
                detail="Caller tier verification unavailable",
            )
        raise HTTPException(status_code=404, detail="Workspace not found")
    if caller_tier == "company":
        raise HTTPException(status_code=403, detail="Forbidden")

    owner_tier = (
        await classify_owner_tier(owner_id, conn=conn)
        if conn is not None
        else await classify_owner_tier(owner_id)
    )
    if owner_tier == "unknown":
        raise OwnerTierUnavailable()
    if owner_tier == "company":
        raise HTTPException(status_code=403, detail="Forbidden")
    if owner_tier == "external":
        raise HTTPException(status_code=404, detail="Workspace not found")

    if await _is_home_stand_in_workspace(
        ws, fetch_if_missing_config=False, conn=conn
    ):
        raise HTTPException(status_code=404, detail="Workspace not found")

    if (
        is_reserved_row(ws)
        or bool(ws.get("is_home"))
        or is_former_home_row(ws)
        or ws.get("status") in ("unbound", "deleted")
    ):
        raise HTTPException(status_code=403, detail="Forbidden")

    if conn is not None:
        await require_team_reader(owner_id, conn=conn)
    else:
        await require_team_reader(owner_id)

    ws_id = str(ws.get("workspace_id") or "").strip()
    sharing = await get_workspace_sharing(ws_id, conn=conn)
    if not bool(sharing.get("shared", False)):
        raise HTTPException(status_code=404, detail="Workspace not found")

    if caller_passed_dict and "config" not in ws:
        if await _is_home_stand_in_workspace(
            ws, fetch_if_missing_config=True, conn=conn
        ):
            raise HTTPException(status_code=404, detail="Workspace not found")
        fetched = (
            await ws_db.get_workspace(ws_id, conn=conn)
            if conn is not None
            else await ws_db.get_workspace(ws_id)
        )
        if is_former_home_row(fetched):
            raise HTTPException(status_code=403, detail="Forbidden")

    return ws


verify_workspace_access = require_workspace_access


async def check_borrowed_thread_readable(
    thread_id: str,
    viewer: str,
    *,
    upstream_access: Any = None,
    conn: Any = None,
) -> bool:
    """Check whether ``viewer`` may read borrowed ancestor ``thread_id`` during replay.

    Reuses the same read-access rules as ordinary thread replay:
    - Outside Dalton multiuser auth: delegates directly to ``upstream_access`` (``thread_access``).
    - Under Dalton multiuser auth (``supabase`` / ``local``): upstream shared-workspace
      holders use ``upstream_access``; Dalton workspaces reuse
      ``require_thread_access(..., channel="web", need="read")`` (covering thread owner,
      workspace owner, and colleague read access).
    """
    from src.server.database.shared_workspaces import is_holder
    from src.server.services.shared_workspaces.access import (
        thread_access as default_thread_access,
    )

    access_fn = upstream_access if upstream_access is not None else default_thread_access
    if not _multiuser_auth_enabled():
        try:
            await (
                access_fn(thread_id, viewer, conn=conn)
                if conn is not None
                else access_fn(thread_id, viewer)
            )
        except HTTPException:
            return False
        return True

    meta = (
        await conv_db.get_thread_auth_meta(thread_id, conn=conn)
        if conn is not None
        else await conv_db.get_thread_auth_meta(thread_id)
    )
    if not meta:
        return False
    owner_id = str(meta.get("thread_user_id") or meta.get("user_id") or "").strip()
    ws_owner_id = str(meta.get("workspace_owner_id") or "").strip() or None
    if is_holder(owner_id) or (ws_owner_id and is_holder(ws_owner_id)):
        try:
            await (
                access_fn(thread_id, viewer, conn=conn)
                if conn is not None
                else access_fn(thread_id, viewer)
            )
        except HTTPException:
            return False
        return True

    try:
        await require_thread_access(
            thread_id,
            viewer,
            need="read",
            conn=conn,
            owner_id=owner_id or None,
            workspace_owner_id=ws_owner_id,
            workspace_id=meta.get("workspace_id"),
            meta=meta,
        )
    except HTTPException:
        return False
    return True


async def require_thread_access(
    thread_id: str,
    user_id: str | None,
    need: str = "read",
    *,
    conn: Any = None,
    owner_id: str | None = None,
    workspace_owner_id: str | None = None,
    workspace_id: str | dict[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
) -> str:
    """Verify caller has ``need`` ('read' | 'write') access to ``thread_id``.

    Workspace admission is delegated to :func:`require_workspace_access` for
    every actor (including thread creators — no creator fast path when a
    workspace is unshared). ``need='write'`` keeps initiator-only continuation
    for this step (to be lifted in the multi-sender step).
    """
    uid = (user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")

    cleaned_need = str(need or "read").strip().lower()
    if cleaned_need not in VALID_NEEDS:
        raise ValueError(f"Unsupported need: {need!r}")

    if not _multiuser_auth_enabled() and not _sharing_auth_enabled():
        if owner_id is not None:
            if owner_id != uid:
                raise HTTPException(status_code=403, detail="Forbidden")
            await _guard_thread_not_foreign_home_stand_in(
                thread_id,
                uid,
                workspace_id=workspace_id,
                workspace_owner_id=workspace_owner_id,
                conn=conn,
            )
            return owner_id
        await auth_api.require_thread_owner(thread_id, uid, conn=conn)
        await _guard_thread_not_foreign_home_stand_in(
            thread_id,
            uid,
            workspace_id=workspace_id,
            workspace_owner_id=workspace_owner_id,
            conn=conn,
        )
        return uid

    resolved_workspace_id = workspace_id
    if meta is None and (resolved_workspace_id is None or owner_id is None or workspace_owner_id is None):
        meta = (
            await conv_db.get_thread_auth_meta(thread_id, conn=conn)
            if conn is not None
            else await conv_db.get_thread_auth_meta(thread_id)
        )
    if resolved_workspace_id is None:
        if not meta or not meta.get("workspace_id"):
            raise HTTPException(status_code=404, detail="Thread not found")
        resolved_workspace_id = meta["workspace_id"]

    thread_owner = str(
        owner_id
        or (meta or {}).get("thread_user_id")
        or (meta or {}).get("user_id")
        or ""
    ).strip()
    ws_owner = str(
        workspace_owner_id
        or (meta or {}).get("workspace_owner_id")
        or (
            resolved_workspace_id.get("user_id")
            if isinstance(resolved_workspace_id, dict)
            else ""
        )
        or ""
    ).strip()
    if not thread_owner:
        if meta is None:
            meta = (
                await conv_db.get_thread_auth_meta(thread_id, conn=conn)
                if conn is not None
                else await conv_db.get_thread_auth_meta(thread_id)
            )
        if not meta:
            raise HTTPException(status_code=404, detail="Thread not found")
        thread_owner = str(
            meta.get("thread_user_id") or meta.get("user_id") or ""
        ).strip()
        if not ws_owner:
            ws_owner = str(meta.get("workspace_owner_id") or "").strip()

    # Personal integration & side-chat private thread gate: non-owners always
    # get 404 (read and write), including the workspace owner.
    if uid != thread_owner:
        if meta is None:
            try:
                meta = (
                    await conv_db.get_thread_auth_meta(thread_id, conn=conn)
                    if conn is not None
                    else await conv_db.get_thread_auth_meta(thread_id)
                )
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(status_code=404, detail="Thread not found") from None
        from src.dalton.services.personal_integration_guard import (
            enforce_personal_thread_owner_only,
        )

        await enforce_personal_thread_owner_only(
            thread_id,
            uid,
            thread_owner=thread_owner,
            meta=meta,
            conn=conn,
        )
        if not isinstance(meta, Mapping) or meta.get("is_shareable_thread") is not True:
            raise HTTPException(status_code=404, detail="Thread not found")

    if _multiuser_auth_enabled():
        if uid != thread_owner or (ws_owner and ws_owner != uid):
            caller_tier = (
                await get_user_tier(uid, conn=conn)
                if conn is not None
                else await get_user_tier(uid)
            )
            if caller_tier == "external":
                raise HTTPException(status_code=404, detail="Thread not found")

    if not _sharing_auth_enabled():
        if uid == thread_owner and (not ws_owner or ws_owner == uid):
            return thread_owner
        await _guard_thread_not_foreign_home_stand_in(
            thread_id,
            uid,
            workspace_id=resolved_workspace_id,
            workspace_owner_id=ws_owner,
            meta=meta,
            conn=conn,
        )
        raise HTTPException(status_code=403, detail="Forbidden")

    # Single canonical workspace admission check for all actors (owner, thread
    # creator, and other colleagues alike).
    try:
        ws = await require_workspace_access(
            resolved_workspace_id,
            uid,
            conn=conn,
        )
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=404, detail="Thread not found") from exc
        raise

    resolved_ws_owner = str(ws.get("user_id") or ws_owner or "").strip()
    resolved_thread_owner = thread_owner or resolved_ws_owner
    if not resolved_thread_owner:
        raise HTTPException(status_code=403, detail="Forbidden")

    # Step-1 invariant: initiator-only write check stays intact until multi-sender step.
    if cleaned_need == "write" and uid != resolved_thread_owner:
        if resolved_ws_owner and uid == resolved_ws_owner:
            raise HTTPException(
                status_code=403,
                detail="该对话由同事发起，工作区所有者仅可查看",
            )
        raise HTTPException(
            status_code=403,
            detail="该对话由同事发起，仅创建者可继续提问",
        )

    return resolved_thread_owner


async def require_workspace_reader(
    workspace_id: str | dict[str, Any] | None,
    user_id: str | None,
    *,
    workspace: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify caller can access the workspace (read and write share one rule)."""
    return await require_workspace_access(
        workspace_id,
        user_id,
        workspace=workspace,
    )


async def require_thread_reader(
    thread_id: str,
    user_id: str | None,
    *,
    conn: Any = None,
    owner_id: str | None = None,
    workspace_owner_id: str | None = None,
    workspace_id: str | dict[str, Any] | None = None,
) -> str:
    """Verify caller can read the thread."""
    return await require_thread_access(
        thread_id,
        user_id,
        need="read",
        conn=conn,
        owner_id=owner_id,
        workspace_owner_id=workspace_owner_id,
        workspace_id=workspace_id,
    )


async def build_dispatched_by_meta(
    user_id: str,
    workspace_owner_id: str | None = None,
    *,
    channel: str,
    name: str | None = None,
    email: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Build ``metadata['dispatched_by']`` payload when ``user_id != workspace_owner_id``."""
    uid = str(user_id or "").strip()
    ws_owner = str(workspace_owner_id or "").strip()
    if not uid or (ws_owner and uid == ws_owner):
        return None
    resolved_name = name
    resolved_email = email
    if not resolved_name and not resolved_email:
        try:
            u_row = (
                await user_db.get_user(uid, conn=conn)
                if conn is not None
                else await user_db.get_user(uid)
            )
            if u_row:
                resolved_name = u_row.get("name")
                resolved_email = u_row.get("email")
        except Exception:
            pass
    cleaned_channel = "cos" if str(channel).strip().lower() == "cos" else "web"
    return {
        "user_id": uid,
        "name": _display_name(resolved_name, resolved_email),
        "email": (resolved_email or "").strip() or None,
        "channel": cleaned_channel,
    }


def _extract_notice_wakeup_id(notice: Any) -> str | None:
    if isinstance(notice, Mapping):
        val = notice.get("wakeup_id") or notice.get("id")
    else:
        val = getattr(notice, "wakeup_id", None) or getattr(notice, "id", None)
    return str(val).strip() if val else None


async def terminate_revoked_wakeup(
    thread_id: str | None,
    wakeup_id: str | None,
) -> None:
    """Terminate a wakeup whose origin channel was revoked (`end_wakeup(..., 'disabled')`)."""
    tid = str(thread_id or "").strip()
    wid = str(wakeup_id or "").strip()
    if not tid or not wid:
        return
    from src.server.services.wakeups.cancel import end_wakeup

    try:
        await end_wakeup(tid, wid, "disabled")
    except RuntimeError as exc:
        if "Conversation database pool is not open" in str(exc):
            return
        raise


def extract_wakeup_notice_ids(request: Any) -> list[str]:
    """Return all wakeup IDs present in ``request.wakeup.notices``."""
    if request is None:
        return []
    wakeup_payload = getattr(request, "wakeup", None)
    if not isinstance(wakeup_payload, Mapping):
        return []
    notices = wakeup_payload.get("notices")
    if not isinstance(notices, (list, tuple)):
        return []
    wids: list[str] = []
    for notice in notices:
        wid = _extract_notice_wakeup_id(notice)
        if wid:
            wids.append(wid)
    return wids


async def is_wakeup_notice_revoked(
    *,
    thread_id: str | None,
    wakeup_id: str | None,
    user_id: str | None,
    wakeup_row: Mapping[str, Any] | None = None,
    conn: Any = None,
) -> bool:
    """Return True when ``wakeup_id`` belongs to a colleague thread whose workspace sharing is revoked."""
    if not _sharing_auth_enabled():
        return False
    tid = str(thread_id or "").strip()
    wid = str(wakeup_id or "").strip()
    uid = str(user_id or "").strip()
    if not tid or not wid or not uid:
        return False

    from src.server.database import conversation as conv_db

    thread = await conv_db.get_thread_by_id(tid)
    if not isinstance(thread, Mapping):
        return False

    ws_id = str(thread.get("workspace_id") or "").strip()
    if not ws_id:
        return False
    thread_meta = (
        thread.get("metadata")
        if isinstance(thread.get("metadata"), Mapping)
        else None
    )
    dispatched_by = (
        thread_meta.get("dispatched_by")
        if isinstance(thread_meta, Mapping)
        and isinstance(thread_meta.get("dispatched_by"), Mapping)
        else None
    )

    ws = await ws_db.get_workspace(ws_id)

    ws_owner_id = str((ws or {}).get("user_id") or "").strip()
    is_colleague_thread = bool(
        (ws_owner_id and ws_owner_id != uid)
        or (ws is None and dispatched_by is not None)
    )
    if not is_colleague_thread:
        return False

    try:
        await require_workspace_access(
            ws if isinstance(ws, dict) else ws_id,
            uid,
            workspace=ws if isinstance(ws, dict) else None,
            conn=conn,
        )
    except HTTPException as exc:
        if exc.status_code in (403, 404):
            return True
        raise
    except ColleagueAccessRevokedError:
        return True
    return False


async def end_revoked_wake_jobs(
    *,
    thread_id: str,
    jobs: list[dict[str, Any]],
    default_wakeup_id: str,
) -> None:
    """Terminate revoked wakeup notices among a wake claim's head and riders."""
    from src.server.database.wakeups import fire as fire_db
    from src.server.services.wakeups.cancel import end_wakeup

    ended_any = False
    for job in jobs:
        payload = job.get("payload") or {}
        wid = str(payload.get("wakeup_id") or "").strip()
        uid = str(payload.get("user_id") or "").strip()
        job_id = str(job.get("hook_outbox_id") or "").strip()
        if not wid:
            continue
        if job_id and not await fire_db.job_owed(job_id):
            ended_any = True
            continue
        try:
            revoked = await is_wakeup_notice_revoked(
                thread_id=thread_id,
                wakeup_id=wid,
                user_id=uid,
            )
        except RuntimeError as exc:
            if "Conversation database pool is not open" in str(exc):
                revoked = False
            else:
                raise
        if revoked:
            await end_wakeup(thread_id, wid, "disabled")
            ended_any = True
    if not ended_any and default_wakeup_id:
        await end_wakeup(thread_id, default_wakeup_id, "disabled")


async def filter_wakeup_notices_by_access(
    thread_id: str | None,
    user_id: str | None,
    workspace_id: str | dict[str, Any] | None,
    request: Any,
    *,
    conn: Any = None,
) -> None:
    """Terminate all ``request.wakeup.notices`` and raise when workspace sharing is revoked."""
    if request is None:
        return
    wakeup_payload = getattr(request, "wakeup", None)
    if not isinstance(wakeup_payload, Mapping):
        return
    notices = wakeup_payload.get("notices")
    if not isinstance(notices, (list, tuple)) or not notices:
        return

    try:
        await require_workspace_access(
            workspace_id,
            user_id,
            workspace=workspace_id if isinstance(workspace_id, dict) else None,
            conn=conn,
        )
    except (HTTPException, ColleagueAccessRevokedError) as exc:
        if isinstance(exc, HTTPException) and exc.status_code not in (403, 404):
            raise
        for notice in notices:
            await terminate_revoked_wakeup(thread_id, _extract_notice_wakeup_id(notice))
        raise ColleagueAccessRevokedError() from exc


async def verify_locked_wakeup_notices(
    conn: Any,
    *,
    thread_id: str,
    turn_user_id: str,
    workspace: dict[str, Any],
    wakeup_notice_ids: list[str] | tuple[str, ...],
) -> None:
    """Re-verify workspace sharing inside START under lock; disable all notices if revoked."""
    wids = [str(w or "").strip() for w in wakeup_notice_ids if str(w or "").strip()]
    if not wids:
        return
    try:
        await require_workspace_access(
            dict(workspace),
            turn_user_id,
            workspace=dict(workspace),
            conn=conn,
        )
    except (HTTPException, ColleagueAccessRevokedError) as exc:
        if isinstance(exc, HTTPException) and exc.status_code not in (403, 404):
            raise
        for wid in wids:
            await terminate_revoked_wakeup(thread_id, wid)
        raise ColleagueAccessRevokedError() from exc


async def resolve_colleague_turn_admission(
    *,
    user_id: str,
    workspace_id: str | None,
    thread_id: str | None,
    request: Any,
    is_existing_colleague_thread: bool,
    is_internal: bool,
    is_dispatch: bool,
    requested_workspace_fn: Any,
) -> tuple[dict[str, Any] | None, str]:
    """Admit a turn's workspace under the single sharing rule (no tail turns)."""
    if is_existing_colleague_thread:
        await filter_wakeup_notices_by_access(
            thread_id,
            user_id,
            workspace_id,
            request,
        )

    request_origin = (
        getattr(request, "origin_thread_meta", None)
        or getattr(request, "origin", None)
        or getattr(request, "origin_home_thread_id", None)
        or getattr(request, "origin_dispatch_gen", None)
        if request is not None and (is_internal or is_dispatch)
        else None
    )
    origin_channel = "cos" if request_origin else "web"

    if is_existing_colleague_thread:
        workspace = await requested_workspace_fn(
            user_id,
            workspace_id,
            is_existing_colleague_thread=True,
        )
        return workspace, origin_channel

    workspace = await requested_workspace_fn(user_id, workspace_id)
    return workspace, origin_channel


# DALTON-HOOK(coverage-units): accept optional snapshot connection for REPEATABLE READ readers.
async def list_team_workspaces(current_user_id: str, *, conn: Any = None) -> list[dict[str, Any]]:
    """Return colleagues' shared workspaces (``shared = TRUE``) grouped by user."""
    if not _sharing_auth_enabled():
        return []

    uid = (
        await require_team_reader(current_user_id, conn=conn)
        if conn is not None
        else await require_team_reader(current_user_id)
    )
    caller_tier = (
        await get_user_tier(uid, conn=conn)
        if conn is not None
        else await get_user_tier(uid)
    )
    if caller_tier in ("external", "company"):
        return []
    allowed_emails = sorted(
        await get_team_member_emails(conn=conn)
        if conn is not None
        else await get_team_member_emails()
    )

    owner_tiers: dict[str, str] = {}
    async with get_db_connection(conn) as owned_conn:
        async with owned_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT
                    w.workspace_id,
                    w.user_id,
                    w.name,
                    w.description,
                    w.status,
                    w.config,
                    w.created_at,
                    w.updated_at,
                    w.last_activity_at,
                    u.email AS owner_email,
                    u.name AS owner_name,
                    u.avatar_url AS owner_avatar_url,
                    COALESCE(s.shared, FALSE) AS shared
                FROM workspaces w
                JOIN users u ON w.user_id = u.user_id
                LEFT JOIN dalton_workspace_sharing s ON s.workspace_id = w.workspace_id
                WHERE w.user_id <> %s
                  AND w.status <> 'deleted'
                  AND w.status <> 'unbound'
                  AND COALESCE(s.shared, FALSE) IS TRUE
                  AND (
                      EXISTS (
                          SELECT 1 FROM dalton_user_roles dr
                          WHERE dr.user_id = w.user_id
                      )
                      OR LOWER(BTRIM(u.email)) = ANY(%s)
                      OR EXISTS (
                          SELECT 1 FROM dalton_members dm
                          WHERE LOWER(BTRIM(dm.email)) = LOWER(BTRIM(u.email))
                      )
                  )
                ORDER BY
                    COALESCE(NULLIF(BTRIM(u.name), ''), LOWER(BTRIM(u.email))) ASC,
                    COALESCE(w.last_activity_at, w.updated_at) DESC,
                    w.updated_at DESC
                """,
                (uid, allowed_emails),
            )
            rows = [dict(r) for r in await cur.fetchall()]
        if _multiuser_auth_enabled() and rows:
            from src.dalton.access_tiers import classify_owner_tiers_batch

            owner_ids = [
                str(r["user_id"])
                for r in rows
                if not (
                    is_reserved_row(r) or bool(r.get("is_home")) or is_former_home_row(r)
                )
            ]
            owner_tiers = dict(
                await classify_owner_tiers_batch(owner_ids, conn=owned_conn)
            )

    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        if is_reserved_row(row) or bool(row.get("is_home")) or is_former_home_row(row):
            continue
        if not bool(row.get("shared", False)):
            continue
        owner_uid = str(row["user_id"])
        owner_tier = owner_tiers.get(owner_uid)
        if owner_tier is None:
            owner_tier = _classify_owner_row_tier(owner_uid, row.get("owner_email"))
            owner_tiers[owner_uid] = owner_tier
        if owner_tier in ("unknown", "company", "external"):
            if owner_tier == "unknown":
                logger.warning(
                    "Skipping workspace row with unresolvable owner tier "
                    "(owner_user_id=%s, workspace_id=%s)",
                    owner_uid,
                    row.get("workspace_id"),
                )
            continue

        owner_email = str(row.get("owner_email") or "").strip()
        member_ok = (
            await is_team_member(owner_email, conn=conn)
            if conn is not None
            else await is_team_member(owner_email)
        )
        if not member_ok:
            continue
        owner_display = _display_name(row.get("owner_name"), owner_email)
        member = grouped.get(owner_uid)
        if member is None:
            member = {
                "user_id": owner_uid,
                "email": owner_email,
                "display_name": owner_display,
                "name": owner_display,
                "avatar_url": row.get("owner_avatar_url"),
                "workspaces": [],
            }
            grouped[owner_uid] = member

        updated_at = row.get("updated_at")
        last_activity_at = row.get("last_activity_at")
        created_at = row.get("created_at")
        from src.dalton.settings import is_coverage_units_enabled

        ws_entry: dict[str, Any] = {
            "workspace_id": str(row["workspace_id"]),
            "user_id": owner_uid,
            "owner_name": owner_display,
            "owner_email": owner_email,
            "name": row.get("name") or "Workspace",
            "description": row.get("description"),
            "status": row.get("status") or "stopped",
            "is_home": False,
            "shared": True,
            "web_access": "rw",
            "cos_access": "rw",
            "access": "rw",
            "read_only": False,
            "updated_at": (
                updated_at.isoformat()
                if hasattr(updated_at, "isoformat")
                else updated_at
            ),
            "last_activity_at": (
                last_activity_at.isoformat()
                if hasattr(last_activity_at, "isoformat")
                else last_activity_at
            ),
            "created_at": (
                created_at.isoformat()
                if hasattr(created_at, "isoformat")
                else created_at
            ),
        }
        if is_coverage_units_enabled():
            ws_entry["is_historical_duplicate"] = is_historical_duplicate_workspace(row)
        member["workspaces"].append(ws_entry)

    return list(grouped.values())


async def list_colleague_cos_workspaces(
    current_user_id: str,
) -> list[dict[str, Any]]:
    """Return colleagues' shared workspaces (single rule: ``shared = TRUE``)."""
    groups = await list_team_workspaces(current_user_id)
    return [ws for member in groups for ws in (member.get("workspaces") or [])]


def is_agent_message_recipient_allowed(
    target: Mapping[str, Any] | None,
    sender_user_id: str,
) -> bool:
    """Return True iff ``target`` is a thread owned by ``sender_user_id`` (not a colleague's thread).

    In Dalton's shared personal workspaces, a colleague A can open a thread inside
    workspace owner B's workspace (``w.user_id == B``, ``t.user_id == A``).
    Owner B's agent must never be allowed to send ``message_agent`` (or deliver
    an ``automation_stopped`` notice) into colleague A's thread.
    """
    if not isinstance(target, Mapping) or not sender_user_id:
        return False
    uid = str(sender_user_id).strip()
    ws_owner = str(target.get("user_id") or "").strip()
    if ws_owner and ws_owner != uid:
        return False
    thread_owner = target.get("thread_user_id")
    if thread_owner is not None and str(thread_owner).strip() != uid:
        return False
    meta = target.get("thread_metadata")
    if isinstance(meta, Mapping):
        disp = meta.get("dispatched_by")
        if isinstance(disp, Mapping):
            disp_uid = str(disp.get("user_id") or "").strip()
            if disp_uid and disp_uid != uid:
                return False
    return True


def is_colleague_workspace_turn(
    *,
    shared: bool,
    sender_id: str | None,
    workspace_owner_id: str | None,
) -> bool:
    """Return True iff a non-shared turn runs in another user's personal workspace.

    Shared by ``should_omit_agent_messages_tool`` and
    ``turn_reports_back_own_data`` so colleague turns omit ``message_agent``
    and its ``reports_back`` prompt clause under one rule.
    """
    if shared:
        return False
    sender = str(sender_id or "").strip()
    owner = str(workspace_owner_id or "").strip()
    return bool(owner and sender and owner != sender)


def should_omit_agent_messages_tool(
    tool_set_name: str,
    *,
    own_data: bool,
    sender_id: str | None,
    workspace_owner_id: str | None,
    owner_id: str | None = None,
) -> bool:
    """Return True iff ``tool_set_name`` is ``agent_messages`` on a colleague turn."""
    return tool_set_name == "agent_messages" and is_colleague_workspace_turn(
        shared=not own_data,
        sender_id=sender_id,
        workspace_owner_id=workspace_owner_id or owner_id,
    )


def turn_reports_back_own_data(
    identity: Any,
    workspace_owner_id: str | None,
    user_id: str | None,
) -> bool:
    """Return ``own_data`` for ``build_turn_context`` (False on shared or colleague turns)."""
    shared = bool(getattr(identity, "shared", False))
    return not shared and not is_colleague_workspace_turn(
        shared=shared,
        sender_id=user_id,
        workspace_owner_id=workspace_owner_id,
    )


def enrich_thread_lifecycle_fields(
    row: Mapping[str, Any],
    base_lifecycle: Mapping[str, Any],
    *,
    current_user_id: str | None = None,
) -> dict[str, Any]:
    """Attach colleague-dispatch fields (``thread_user_id``, ``workspace_owner_id``,
    ``dispatched_by``) and isolate unread state for non-owner viewers."""
    meta = row.get("metadata") or {}
    thread_user_id = (
        str(row["thread_user_id"])
        if row.get("thread_user_id")
        else (str(row["user_id"]) if row.get("user_id") else None)
    )
    workspace_owner_id = (
        str(row["workspace_owner_id"]) if row.get("workspace_owner_id") else None
    )
    dispatched_by = row.get("dispatched_by") or (
        meta.get("dispatched_by") if isinstance(meta, Mapping) else None
    )
    extra: dict[str, Any] = {
        "thread_user_id": thread_user_id,
        "workspace_owner_id": workspace_owner_id,
        "dispatched_by": dispatched_by if isinstance(dispatched_by, dict) else None,
    }
    if not base_lifecycle:
        if current_user_id and thread_user_id and str(current_user_id) != thread_user_id:
            extra["is_read"] = True
        return extra
    lc = dict(base_lifecycle)
    if current_user_id and thread_user_id and str(current_user_id) != thread_user_id:
        lc["unseen"] = False
        lc["is_read"] = True
        lc["last_seen_run_seq"] = max(
            int(lc.get("last_seen_run_seq") or 0),
            int(lc.get("latest_run_seq") or 0),
        )
    else:
        lc["is_read"] = not bool(lc.get("unseen"))
    return {**lc, **extra}


if TYPE_CHECKING:
    from src.server.database.account_disables import AccountDisables


async def resolve_skill_listing_audience(
    owner_user_id: str,
    owner_disables: AccountDisables,
    audience_user_id: str | None,
) -> tuple[str, AccountDisables]:
    """Resolve the effective audience user id and account disables for a skills listing.

    In a shared workspace view, skill settings follow ``owner_user_id`` while
    platform MCP audience and account disables follow ``audience_user_id``.
    """
    from src.server.database import account_disables

    audience_id = audience_user_id if audience_user_id is not None else owner_user_id
    if audience_id == owner_user_id:
        return audience_id, owner_disables
    return audience_id, await account_disables.list_account_disables(audience_id)
