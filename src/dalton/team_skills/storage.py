"""Object-storage and inline-blob helpers for ``dalton_team_skills``.

Each install gets its own ``team-skills/<team_skill_id>/<hex>.zip`` key so
deleting a row can drop its object directly after commit with no refcount lock.
"""

from __future__ import annotations

import asyncio
import io
import logging
import zipfile
from collections.abc import Mapping
from typing import Any

from src.dalton.database.team_skills import get_team_skill_archive_blob
from src.dalton.storage_key_prefixes import TEAM_SKILLS_KEY_ROOT
from src.server.services import skill_archive_storage
from src.server.services.user_skills.validate import zip_entry
from src.utils.storage import upload_bytes as _storage_upload_bytes

logger = logging.getLogger(__name__)

_ARCHIVE_CONTENT_TYPE = "application/zip"


def build_team_skill_key(team_skill_id: str, content_hash: str) -> str:
    """Build the per-install ``team-skills/<team_skill_id>/<hex>.zip`` key."""
    if not skill_archive_storage._OWNER_ID_RE.match(team_skill_id):
        raise skill_archive_storage.SkillArchiveStorageError(
            f"Refusing to build storage key for unsafe team_skill_id: {team_skill_id!r}"
        )
    if not skill_archive_storage._CONTENT_HASH_RE.match(content_hash):
        raise skill_archive_storage.SkillArchiveStorageError(
            f"Refusing to build storage key for unsafe content_hash: {content_hash!r}"
        )
    return f"{TEAM_SKILLS_KEY_ROOT}/{team_skill_id}/{content_hash.removeprefix('sha256:')}.zip"


async def store_team_skill_archive(
    *,
    team_skill_id: str,
    content: bytes,
    content_hash: str,
) -> str | None:
    """Upload canonical zip bytes under this install's unique key.

    Returns ``None`` when object storage is not configured (caller stores inline).
    Raises :class:`skill_archive_storage.SkillArchiveUploadError` when configured
    but upload fails.
    """
    if not skill_archive_storage.is_configured():
        return None
    storage_key = build_team_skill_key(team_skill_id, content_hash)
    ok = await asyncio.to_thread(
        _storage_upload_bytes, storage_key, content, _ARCHIVE_CONTENT_TYPE
    )
    if not ok:
        logger.error("Failed to upload team skill archive (key=%s)", storage_key)
        raise skill_archive_storage.SkillArchiveUploadError(
            "Could not store the skill archive. Please retry."
        )
    return storage_key


async def delete_team_skill_archive(storage_key: str | None) -> bool:
    """Best-effort delete of one install's unique object key."""
    return await skill_archive_storage.delete_archive(storage_key)


async def fetch_team_skill_blob(team_skill_id: str) -> bytes:
    """Fetch inline zip bytes for one team skill, or raise ``SkillArchiveFetchError``."""
    blob = await get_team_skill_archive_blob(team_skill_id)
    if blob is None:
        raise skill_archive_storage.SkillArchiveFetchError(
            f"Team skill {team_skill_id!r} has neither a storage key nor an inline blob"
        )
    return blob


async def fetch_team_skill_archive(row: Mapping[str, Any]) -> bytes:
    """Fetch canonical archive bytes from object storage or inline blob."""
    archive_key = row.get("archive_key")
    if archive_key:
        return await skill_archive_storage.fetch_archive(str(archive_key))
    team_skill_id = row.get("team_skill_id")
    if not team_skill_id:
        raise skill_archive_storage.SkillArchiveFetchError(
            "Team skill row is missing team_skill_id and archive_key"
        )
    return await fetch_team_skill_blob(str(team_skill_id))


def wrap_single_skill_md(raw: bytes) -> bytes:
    """Wrap a standalone ``SKILL.md`` upload into a single-file zip for validation."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(zip_entry("SKILL.md", executable=False), raw)
    return buf.getvalue()
