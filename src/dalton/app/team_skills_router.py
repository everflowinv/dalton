"""Dalton deployment-wide team skills router (``/api/v1/dalton/team-skills``).

Reads accept any authenticated user (admin, internal, external) with built-in
listings and previews routed through the same audience/hidden-skill gates as
the personal skills API. Writes (upload/delete) require an interactive
administrator web session via ``AdminSessionUserId``.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
import zipfile
from typing import Any

from fastapi import APIRouter, File, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel

from src.dalton.database.team_skills import (
    TeamSkillNameExists,
    delete_team_skill,
    get_team_skill,
    insert_team_skill,
    list_team_skills,
)
from src.dalton.deployment_credentials.auth import AdminSessionUserId
from src.dalton.team_skills.storage import (
    delete_team_skill_archive,
    fetch_team_skill_archive,
    store_team_skill_archive,
    wrap_single_skill_md,
)
from src.server.app.skills import (
    _resolve_builtin_skill_folder,
    _validate_name_param,
    get_skill_limits,
)
from src.server.models.skill import SkillContentResponse, SkillLimitsResponse
from src.server.services import skill_archive_storage
from src.server.services.user_skills.browse import ZipFolder, skill_content_response
from src.server.services.user_skills.limits import (
    MAX_SKILL_ARCHIVE_BYTES,
    MAX_SKILL_INLINE_BLOB_BYTES,
)
from src.server.services.user_skills.listing import offered_platform_skills
from src.server.services.user_skills.store import refused
from src.server.services.user_skills.validate import (
    SkillNamesUnavailable,
    SkillValidationError,
    reserved_skill_names,
    validate_skill_archive,
)
from src.server.utils.api import CurrentUserId, handle_api_exceptions
from src.server.utils.uploads import read_capped

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/dalton/team-skills", tags=["Dalton Team Skills"])


def _format_team_skill(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": row["name"],
        "description": row["description"],
        "command": row["name"],
        "origin": "org",
        "size_bytes": int(row.get("archive_bytes") or 0),
        "file_count": int(row.get("file_count") or 0),
        "content_hash": row["content_hash"],
        "uploaded_by": row.get("uploaded_by"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _format_builtin_skill(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": entry["name"],
        "description": entry.get("description") or "",
        "command": entry.get("command") or entry["name"],
        "origin": "platform",
        "readonly": True,
    }


def _maybe_wrap_markdown(raw: bytes, filename: str | None) -> bytes:
    """Wrap a standalone markdown upload as a single-file ``SKILL.md`` zip."""
    lower = (filename or "").strip().lower()
    is_md_name = lower.endswith(".md") or lower == "skill.md"
    if is_md_name and not raw.startswith(b"PK\x03\x04"):
        return wrap_single_skill_md(raw)
    if not lower.endswith(".zip") and not raw.startswith(b"PK\x03\x04"):
        stripped = raw.lstrip()
        if stripped.startswith(b"---"):
            return wrap_single_skill_md(raw)
    return raw


class TeamSkillItem(BaseModel):
    name: str
    description: str
    command: str
    origin: str = "org"
    size_bytes: int
    file_count: int
    content_hash: str
    uploaded_by: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


class BuiltinSkillItem(BaseModel):
    name: str
    description: str
    command: str
    origin: str = "platform"
    readonly: bool = True


class TeamSkillsListResponse(BaseModel):
    team_skills: list[TeamSkillItem]
    builtin_skills: list[BuiltinSkillItem]
    limits: SkillLimitsResponse


@router.get("", response_model=TeamSkillsListResponse)
@handle_api_exceptions("list team skills", logger)
async def list_team_skills_endpoint(user_id: CurrentUserId) -> dict[str, Any]:
    """List deployment-wide team skills and caller-visible built-in skills."""
    team_rows, builtins = await asyncio.gather(
        list_team_skills(),
        offered_platform_skills(user_id),
    )
    limits = await get_skill_limits()
    return {
        "team_skills": [_format_team_skill(r) for r in team_rows],
        "builtin_skills": [_format_builtin_skill(entry) for entry in builtins],
        "limits": limits,
    }


@router.get("/{name}/content", response_model=SkillContentResponse)
@handle_api_exceptions("read team skill content", logger)
async def get_team_skill_content_endpoint(
    name: str,
    user_id: CurrentUserId,
    path: str = Query(
        "SKILL.md",
        max_length=512,
        description="A file in the skill's folder, as listed in ``files``.",
    ),
) -> SkillContentResponse:
    """Preview one file of a team skill or a caller-visible built-in skill."""
    _validate_name_param(name)
    row = await get_team_skill(name)
    if row is not None:
        try:
            data = await fetch_team_skill_archive(row)
        except skill_archive_storage.SkillArchiveFetchError as exc:
            logger.error("stored team skill archive unreadable (name=%s)", name, exc_info=exc)
            raise HTTPException(
                status_code=502, detail="Stored skill archive is unreadable"
            ) from exc
        folder = ZipFolder(data, name)
        if "SKILL.md" not in folder.files:
            raise HTTPException(
                status_code=502, detail="Stored skill archive is unreadable"
            )
    else:
        folder = await _resolve_builtin_skill_folder(
            user_id, name, disabled_skills=frozenset()
        )
    response = await asyncio.to_thread(skill_content_response, folder, name, path)
    if response is None:
        raise HTTPException(status_code=404, detail="File not found")
    return response


@router.post("", response_model=TeamSkillItem, status_code=201)
@handle_api_exceptions("upload team skill", logger)
async def upload_team_skill_endpoint(
    admin_user_id: AdminSessionUserId,
    file: UploadFile = File(...),
) -> dict[str, Any]:
    """Upload a deployment-wide team skill (zip or single ``SKILL.md``)."""
    try:
        raw = await read_capped(file, MAX_SKILL_ARCHIVE_BYTES)
    except HTTPException as exc:
        if exc.status_code != 413:
            raise
        raise refused(
            413,
            "upload_too_large",
            str(exc.detail),
            size=file.size,
            max=MAX_SKILL_ARCHIVE_BYTES,
        ) from exc

    archive_input = _maybe_wrap_markdown(raw, file.filename)
    try:
        validated = await asyncio.to_thread(
            validate_skill_archive, archive_input, upload=True
        )
    except (SkillValidationError, zipfile.BadZipFile) as exc:
        if isinstance(exc, SkillValidationError):
            raise refused(400, exc.code, str(exc), **exc.params) from exc
        raise refused(400, "not_zip", f"not a valid zip archive: {exc}") from exc

    try:
        reserved = reserved_skill_names()
    except SkillNamesUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if validated.name in reserved:
        raise refused(
            409,
            "skill_name_reserved",
            f"/{validated.name} is reserved by a built-in skill or command",
            name=validated.name,
        )

    existing = await get_team_skill(validated.name)
    if existing is not None:
        raise refused(
            409,
            "team_skill_exists",
            f"Team skill {validated.name!r} already exists. Delete it before uploading a new version.",
            name=validated.name,
        )

    team_skill_id = str(uuid.uuid4())
    archive_key: str | None = None
    archive_blob: bytes | None = None
    if skill_archive_storage.is_configured():
        try:
            archive_key = await store_team_skill_archive(
                team_skill_id=team_skill_id,
                content=validated.canonical_zip,
                content_hash=validated.content_hash,
            )
        except skill_archive_storage.SkillArchiveStorageError as exc:
            raise HTTPException(
                status_code=502,
                detail="Could not store the skill archive — please retry.",
            ) from exc
    else:
        if len(validated.canonical_zip) > MAX_SKILL_INLINE_BLOB_BYTES:
            raise refused(
                400,
                "upload_too_large",
                "Object storage is not configured on this deployment; "
                f"skill archives are limited to {MAX_SKILL_INLINE_BLOB_BYTES} bytes",
                size=len(validated.canonical_zip),
                max=MAX_SKILL_INLINE_BLOB_BYTES,
            )
        archive_blob = validated.canonical_zip

    try:
        row = await insert_team_skill(
            team_skill_id=team_skill_id,
            name=validated.name,
            description=validated.description,
            license=validated.license,
            frontmatter=validated.frontmatter,
            allowed_tools=validated.allowed_tools,
            content_hash=validated.content_hash,
            archive_key=archive_key,
            archive_blob=archive_blob,
            archive_bytes=len(validated.canonical_zip),
            file_count=validated.file_count,
            uploaded_by=admin_user_id,
        )
    except TeamSkillNameExists as exc:
        await delete_team_skill_archive(archive_key)
        raise refused(
            409,
            "team_skill_exists",
            f"Team skill {validated.name!r} already exists. Delete it before uploading a new version.",
            name=validated.name,
        ) from exc
    except BaseException:
        await delete_team_skill_archive(archive_key)
        raise

    return _format_team_skill(row)


@router.delete("/{name}", status_code=204)
@handle_api_exceptions("delete team skill", logger)
async def delete_team_skill_endpoint(
    name: str,
    _admin_user_id: AdminSessionUserId,
) -> Response:
    """Delete storage object first (502 keeps the DB row for retry), then hard-delete."""
    _validate_name_param(name)
    row = await get_team_skill(name)
    if row is None:
        raise HTTPException(status_code=404, detail="Team skill not found")
    archive_key = row.get("archive_key")
    if archive_key:
        deleted_obj = await delete_team_skill_archive(str(archive_key))
        if not deleted_obj:
            raise HTTPException(
                status_code=502,
                detail="Could not delete the skill archive — please retry.",
            )
    deleted = await delete_team_skill(name, team_skill_id=str(row.get("team_skill_id") or "") or None)
    if deleted is None:
        raise HTTPException(status_code=404, detail="Team skill not found")
    return Response(status_code=204)
