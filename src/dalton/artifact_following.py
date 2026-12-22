"""Dalton policy hooks for automatic artifact follow passes (``services/artifacts/following``)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from src.server.database.artifacts import Artifact

logger = logging.getLogger(__name__)

WorkspaceLoader = Callable[[str], Awaitable[dict[str, Any] | None]]


def publishing_disabled() -> bool:
    """Return True when deployment master switch ``dalton.artifact_publishing.enabled`` is off."""
    from src.dalton.settings import is_artifact_publishing_enabled

    return not is_artifact_publishing_enabled()


async def refresh_workspace_monitors_and_docs(workspace_id: str) -> None:
    """Refresh workspace monitors and shared documents with ``keep_updated=TRUE``."""
    try:
        from src.dalton.monitors.service import republish_workspace_monitors_after_turn
        from src.dalton.monitors.shared_documents import (
            republish_workspace_shared_documents_after_turn,
        )

        await republish_workspace_monitors_after_turn(workspace_id=workspace_id)
        await republish_workspace_shared_documents_after_turn(workspace_id=workspace_id)
    except Exception:
        logger.warning(
            "Keeping monitors updated in workspace %s failed",
            workspace_id,
            exc_info=True,
        )


def workspace_paused(workspace: dict[str, Any], *, workspace_id: str) -> bool:
    """Return True when the workspace waits for its owner to confirm outbound updates."""
    from src.dalton.settings import is_dalton_sharing_auth_enabled

    if not is_dalton_sharing_auth_enabled():
        return False
    from src.dalton.colleague_outbound_guard import (
        is_workspace_pending_outbound_confirm,
    )

    if not is_workspace_pending_outbound_confirm(workspace):
        return False
    logger.info(
        "Skipping keep_updated_after_turn for workspace %s: pending_outbound_confirm",
        workspace_id,
    )
    return True


def artifact_is_public_audience(artifact: Artifact) -> bool:
    """Return True when an artifact link is publicly reachable (not org-only)."""
    from src.server.services.share_audience import PUBLIC, link_audience

    return link_audience(artifact.audience) == PUBLIC


async def allow_auto_update_artifact(
    artifact: Artifact,
    *,
    workspace_id: str,
    owner_id: str,
    get_workspace: WorkspaceLoader,
) -> bool:
    """Re-check workspace pause state and admin authority before refreshing one artifact."""
    from src.dalton.settings import is_dalton_sharing_auth_enabled

    if is_dalton_sharing_auth_enabled():
        from src.dalton.colleague_outbound_guard import (
            is_workspace_pending_outbound_confirm,
        )

        try:
            fresh_ws = await get_workspace(workspace_id)
        except Exception:
            logger.warning(
                "Skipping keep_updated for artifact %s: failed to re-read workspace %s",
                artifact.artifact_id,
                workspace_id,
                exc_info=True,
            )
            return False
        if not fresh_ws or is_workspace_pending_outbound_confirm(fresh_ws):
            logger.info(
                "Skipping keep_updated for artifact %s: pending_outbound_confirm",
                artifact.artifact_id,
            )
            return False
    if artifact.shared and artifact.keep_updated and artifact_is_public_audience(artifact):
        from src.dalton import access_tiers as _access_tiers
        from src.dalton.settings import is_dalton_multiuser_auth_enabled

        if is_dalton_multiuser_auth_enabled():
            if await _access_tiers.get_user_tier(owner_id) != "admin":
                logger.info(
                    "Skipping public keep_updated for artifact %s: owner %s is not admin",
                    artifact.artifact_id,
                    owner_id,
                )
                return False
    return True


async def has_workspace_auto_update_monitors(workspace_id: str) -> bool:
    """Return True if *workspace_id* has non-public workspace monitors with ``keep_updated=TRUE``."""
    from src.dalton.monitors import db as monitor_db

    return await monitor_db.has_workspace_auto_update_monitors(workspace_id)


async def is_paused_before_commit(
    artifact: Artifact,
    *,
    get_workspace: WorkspaceLoader,
) -> bool:
    """Re-read workspace ``pending_outbound_confirm`` immediately before blob store + commit."""
    if artifact.workspace_id is None:
        return False
    from src.dalton.settings import is_dalton_sharing_auth_enabled

    if not is_dalton_sharing_auth_enabled():
        return False
    from src.dalton.colleague_outbound_guard import (
        is_workspace_pending_outbound_confirm,
    )

    try:
        latest_ws = await get_workspace(artifact.workspace_id)
    except Exception:
        logger.warning(
            "Not refreshing artifact %s: failed to re-read workspace %s before commit",
            artifact.artifact_id,
            artifact.workspace_id,
            exc_info=True,
        )
        return True
    if not latest_ws or is_workspace_pending_outbound_confirm(latest_ws):
        logger.info(
            "Not refreshing artifact %s: pending_outbound_confirm set before commit",
            artifact.artifact_id,
        )
        return True
    return False
