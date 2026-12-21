"""Raw-SQL database access for ``dalton_team_skills``."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src.dalton.database.members import iso_or_none
from src.server.database.pool import get_db_connection

_META_COLUMNS = """
    team_skill_id::text AS team_skill_id,
    name,
    description,
    license,
    frontmatter,
    allowed_tools,
    content_hash,
    archive_key,
    archive_bytes,
    file_count,
    uploaded_by,
    created_at,
    updated_at
"""


class TeamSkillNameExists(Exception):
    """Raised when inserting a team skill whose ``name`` already exists."""

    def __init__(self, name: str) -> None:
        super().__init__(f"Team skill {name!r} already exists")
        self.name = name


def _format_row(row: Mapping[str, Any]) -> dict[str, Any]:
    allowed = row.get("allowed_tools")
    frontmatter = row.get("frontmatter")
    return {
        "team_skill_id": str(row.get("team_skill_id") or ""),
        "name": str(row.get("name") or ""),
        "description": str(row.get("description") or ""),
        "license": row.get("license"),
        "frontmatter": dict(frontmatter) if isinstance(frontmatter, Mapping) else {},
        "allowed_tools": [str(t) for t in allowed] if isinstance(allowed, list) else [],
        "content_hash": str(row.get("content_hash") or ""),
        "archive_key": row.get("archive_key"),
        "archive_bytes": int(row.get("archive_bytes") or 0),
        "file_count": int(row.get("file_count") or 0),
        "uploaded_by": row.get("uploaded_by"),
        "created_at": iso_or_none(row.get("created_at")),
        "updated_at": iso_or_none(row.get("updated_at")),
    }


async def list_team_skills(*, conn: Any = None) -> list[dict[str, Any]]:
    """Return every team skill row ordered by ``name``, without ``archive_blob``."""
    sql = f"""
        SELECT {_META_COLUMNS}
        FROM dalton_team_skills
        ORDER BY name ASC
    """
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql)
            rows = await cur.fetchall()
            return [_format_row(r) for r in rows if isinstance(r, Mapping)]


async def get_team_skill(name: str, *, conn: Any = None) -> dict[str, Any] | None:
    """Fetch one team skill row by ``name``, without ``archive_blob``."""
    sql = f"""
        SELECT {_META_COLUMNS}
        FROM dalton_team_skills
        WHERE name = %s
    """
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (name,))
            row = await cur.fetchone()
            return _format_row(row) if isinstance(row, Mapping) else None


async def get_team_skill_archive_blob(
    team_skill_id: str,
    *,
    conn: Any = None,
) -> bytes | None:
    """Fetch inline zip bytes for one team skill row by UUID."""
    sql = """
        SELECT archive_blob
        FROM dalton_team_skills
        WHERE team_skill_id = %s::uuid
    """
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (team_skill_id,))
            row = await cur.fetchone()
            if not isinstance(row, Mapping) or row.get("archive_blob") is None:
                return None
            return bytes(row["archive_blob"])


async def insert_team_skill(
    *,
    team_skill_id: str,
    name: str,
    description: str,
    license: str | None,
    frontmatter: Mapping[str, Any],
    allowed_tools: list[str],
    content_hash: str,
    archive_key: str | None,
    archive_blob: bytes | None,
    archive_bytes: int,
    file_count: int,
    uploaded_by: str | None,
    conn: Any = None,
) -> dict[str, Any]:
    """Insert a new team skill row; raises :class:`TeamSkillNameExists` on conflict."""
    sql = f"""
        INSERT INTO dalton_team_skills (
            team_skill_id,
            name,
            description,
            license,
            frontmatter,
            allowed_tools,
            content_hash,
            archive_key,
            archive_blob,
            archive_bytes,
            file_count,
            uploaded_by
        )
        VALUES (
            %s::uuid, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
        )
        RETURNING {_META_COLUMNS}
    """
    params = (
        team_skill_id,
        name,
        description,
        license,
        Jsonb(dict(frontmatter)),
        list(allowed_tools),
        content_hash,
        archive_key,
        archive_blob,
        int(archive_bytes),
        int(file_count),
        uploaded_by,
    )
    try:
        async with get_db_connection(conn) as c:
            async with c.cursor(row_factory=dict_row) as cur:
                await cur.execute(sql, params)
                row = await cur.fetchone()
                if conn is None:
                    await c.commit()
    except UniqueViolation as exc:
        raise TeamSkillNameExists(name) from exc
    if not isinstance(row, Mapping):
        raise RuntimeError("INSERT INTO dalton_team_skills returned no row")
    return _format_row(row)


async def delete_team_skill(
    name: str,
    *,
    team_skill_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Hard-delete a team skill by ``name`` (and, when given, the exact
    ``team_skill_id`` read before, so a same-name re-upload is never removed)."""
    sql = """
        DELETE FROM dalton_team_skills
        WHERE name = %s AND (%s::uuid IS NULL OR team_skill_id = %s::uuid)
        RETURNING team_skill_id::text AS team_skill_id, name, archive_key
    """
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (name, team_skill_id, team_skill_id))
            row = await cur.fetchone()
            if conn is None:
                await c.commit()
    if not isinstance(row, Mapping):
        return None
    return {
        "team_skill_id": str(row.get("team_skill_id") or ""),
        "name": str(row.get("name") or ""),
        "archive_key": row.get("archive_key"),
    }
