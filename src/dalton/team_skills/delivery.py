"""Adapter projecting ``dalton_team_skills`` rows into ``CatalogDelivery``."""

from __future__ import annotations

import logging

from src.dalton.database.team_skills import list_team_skills
from src.server.services.org_catalog.delivery import NO_CATALOG, CatalogDelivery

logger = logging.getLogger(__name__)


async def load_team_catalog_delivery(_user_id: str = "") -> CatalogDelivery:
    """Return every deployment-wide team skill formatted as a ``CatalogDelivery``.

    ``catalog_item_id`` stays ``None`` so upstream UI components (e.g.
    ``OrgSkillCell``) never offer a dead link to ``/api/v1/org-catalog/items/*``
    while keeping ``origin="org"`` read-only delivery and prune semantics intact.
    """
    try:
        rows = await list_team_skills()
    except Exception:
        # Same policy as the catalog path: a turn goes without the team's skills
        # rather than fail when they cannot be read.
        logger.warning("[team_skills] team skills unreadable; none this turn", exc_info=True)
        return CatalogDelivery(known=False)
    if not rows:
        return NO_CATALOG
    return CatalogDelivery(
        tuple(
            {
                "name": r["name"],
                "description": r["description"],
                "content_hash": r["content_hash"],
                "archive_key": r["archive_key"],
                "archive_bytes": r["archive_bytes"],
                "file_count": r["file_count"],
                "workspace_id": None,
                "catalog_item_id": None,
                "catalog_version": None,
                "catalog_draft": False,
                "team_skill_id": r["team_skill_id"],
            }
            for r in rows
        )
    )
