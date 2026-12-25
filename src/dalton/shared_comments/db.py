"""Raw psycopg3 persistence for shared file comments and messages.

Lock order on every mutating transaction:
``share_links`` (FOR UPDATE) -> ``dalton_shared_documents`` (read) ->
``dalton_shared_file_comments`` (FOR UPDATE).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

import psycopg
from psycopg.rows import dict_row

from src.dalton.access_tiers import get_user_tier
from src.dalton.monitors import shared_documents as shared_doc_service
from src.dalton.monitors.models import SharedDocumentRecord
from src.server.database.artifacts.records import clip_title
from src.server.database.pool import get_db_connection
from src.server.utils.pg_sanitize import SafeJson


class SharedCommentNotFound(LookupError):
    """The file, comment, or message was not found or is not commentable."""


class SharedCommentForbidden(Exception):
    """The caller may view the file but cannot perform this action."""

    def __init__(self, code: str = "forbidden", message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


class SharedCommentConflict(Exception):
    """The comment or message state does not allow this change."""

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


@dataclass(frozen=True)
class SharedFileCommentMessage:
    message_id: str
    comment_id: str
    seq: int
    author: Literal["user", "agent"]
    body: str
    written_by_user_id: str | None
    written_by_name: str | None
    request_key: str | None
    asked_agent: bool
    run_status: str | None
    created_at: datetime
    updated_at: datetime | None
    attempt_id: str | None = None
    model_name: str | None = None
    reasoning_effort: str | None = None
    run_error: dict[str, Any] | None = None


@dataclass(frozen=True)
class SharedFileComment:
    comment_id: str
    artifact_id: str
    number: int
    version_seq: int
    path: str
    file_sha256: str | None
    title: str | None
    anchor: dict[str, Any]
    status: Literal["open", "resolved"]
    created_by_user_id: str
    created_by_name: str | None
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None
    messages: tuple[SharedFileCommentMessage, ...] = ()


_COMMENT_COLUMNS = """
    c.comment_id::text AS comment_id,
    c.artifact_id::text AS artifact_id,
    c.number,
    c.version_seq,
    c.path,
    c.file_sha256,
    c.title,
    c.anchor,
    c.status,
    c.created_by_user_id,
    c.created_by_name,
    c.created_at,
    c.updated_at,
    c.resolved_at
"""

_MESSAGE_COLUMNS = """
    m.message_id::text AS message_id,
    m.comment_id::text AS comment_id,
    m.seq,
    m.author,
    m.body,
    m.written_by_user_id,
    m.written_by_name,
    m.request_key::text AS request_key,
    m.asked_agent,
    m.run_status,
    m.attempt_id::text AS attempt_id,
    m.model_name,
    m.reasoning_effort,
    m.run_error,
    m.created_at,
    m.updated_at
"""


def _row_to_message(row: dict[str, Any]) -> SharedFileCommentMessage:
    raw_err = row.get("run_error")
    return SharedFileCommentMessage(
        message_id=str(row["message_id"]),
        comment_id=str(row["comment_id"]),
        seq=int(row["seq"]),
        author=row["author"],
        body=str(row["body"]),
        written_by_user_id=row.get("written_by_user_id"),
        written_by_name=row.get("written_by_name"),
        request_key=row.get("request_key"),
        asked_agent=bool(row.get("asked_agent")),
        run_status=row.get("run_status"),
        created_at=row["created_at"],
        updated_at=row.get("updated_at"),
        attempt_id=str(row["attempt_id"]) if row.get("attempt_id") else None,
        model_name=row.get("model_name"),
        reasoning_effort=row.get("reasoning_effort"),
        run_error=dict(raw_err) if isinstance(raw_err, dict) else None,
    )


def _row_to_comment(
    row: dict[str, Any], messages: Sequence[SharedFileCommentMessage] = ()
) -> SharedFileComment:
    return SharedFileComment(
        comment_id=str(row["comment_id"]),
        artifact_id=str(row["artifact_id"]),
        number=int(row["number"]),
        version_seq=int(row["version_seq"]),
        path=str(row["path"]),
        file_sha256=row.get("file_sha256"),
        title=row.get("title"),
        anchor=dict(row.get("anchor") or {}),
        status=row["status"],
        created_by_user_id=str(row["created_by_user_id"]),
        created_by_name=row.get("created_by_name"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        resolved_at=row.get("resolved_at"),
        messages=tuple(messages),
    )


async def _load_messages_for_comments(
    cur: Any, comment_ids: Sequence[str]
) -> dict[str, list[SharedFileCommentMessage]]:
    if not comment_ids:
        return {}
    await cur.execute(
        f"""
        SELECT {_MESSAGE_COLUMNS}
          FROM dalton_shared_file_comment_messages m
         WHERE m.comment_id = ANY(%s::uuid[])
         ORDER BY m.comment_id, m.seq
        """,
        (list(comment_ids),),
    )
    grouped: dict[str, list[SharedFileCommentMessage]] = {}
    for row in await cur.fetchall():
        msg = _row_to_message(row)
        grouped.setdefault(msg.comment_id, []).append(msg)
    return grouped


async def _read_comment_in_cur(
    cur: Any, artifact_id: str, comment_id: str
) -> SharedFileComment | None:
    await cur.execute(
        f"""
        SELECT {_COMMENT_COLUMNS}
          FROM dalton_shared_file_comments c
         WHERE c.comment_id = %s::uuid
           AND c.artifact_id = %s::uuid
        """,
        (comment_id, artifact_id),
    )
    row = await cur.fetchone()
    if row is None:
        return None
    grouped = await _load_messages_for_comments(cur, [str(row["comment_id"])])
    return _row_to_comment(row, grouped.get(str(row["comment_id"]), ()))


async def _lock_share_link_and_verify_in_cur(
    cur: Any, *, artifact_id: str, viewer_id: str
) -> tuple[dict[str, Any], SharedDocumentRecord, str]:
    await cur.execute(
        """
        SELECT artifact_id::text AS artifact_id, path
          FROM share_links
         WHERE artifact_id = %s::uuid
           FOR UPDATE
        """,
        (artifact_id,),
    )
    link_row = await cur.fetchone()
    if link_row is None:
        raise SharedCommentNotFound(artifact_id)
    conn = cur.connection
    doc = await shared_doc_service._select_doc_by_artifact_in_cur(cur, artifact_id)
    commentable = await shared_doc_service.resolve_commentable_shared_document(
        artifact_id, viewer_id, doc=doc, conn=conn
    )
    if commentable is None:
        raise SharedCommentNotFound(artifact_id)
    live_tier = await get_user_tier(viewer_id, conn=conn)
    return link_row, commentable, live_tier


async def _lock_comment_in_cur(
    cur: Any, *, artifact_id: str, comment_id: str
) -> SharedFileComment:
    await cur.execute(
        f"""
        SELECT {_COMMENT_COLUMNS}
          FROM dalton_shared_file_comments c
         WHERE c.comment_id = %s::uuid
           AND c.artifact_id = %s::uuid
           FOR UPDATE
        """,
        (comment_id, artifact_id),
    )
    row = await cur.fetchone()
    if row is None:
        raise SharedCommentNotFound(comment_id)
    grouped = await _load_messages_for_comments(cur, [str(row["comment_id"])])
    return _row_to_comment(row, grouped.get(str(row["comment_id"]), ()))


async def _lookup_user_name_in_cur(cur: Any, user_id: str) -> str | None:
    await cur.execute("SELECT name FROM users WHERE user_id = %s", (user_id,))
    row = await cur.fetchone()
    if row is None:
        return None
    raw = row.get("name")
    return str(raw) if raw is not None else None


async def _find_by_request_key_in_cur(
    cur: Any, *, user_id: str, request_key: str
) -> dict[str, Any] | None:
    await cur.execute(
        """
        SELECT m.comment_id::text AS comment_id,
               m.seq,
               c.artifact_id::text AS artifact_id
          FROM dalton_shared_file_comment_messages m
          JOIN dalton_shared_file_comments c ON c.comment_id = m.comment_id
         WHERE m.written_by_user_id = %s
           AND m.request_key = %s::uuid
        """,
        (user_id, request_key),
    )
    return await cur.fetchone()


async def find_comment_by_request_key(
    *,
    artifact_id: str,
    user_id: str,
    request_key: str,
    comment_id: str | None = None,
) -> SharedFileComment | None:
    """Lookup an existing comment matching ``(user_id, request_key)`` for idempotent replay.

    Raises ``SharedCommentConflict("request_key_conflict")`` when the key was
    already used on a different artifact, comment, or message slot.
    """
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            existing = await _find_by_request_key_in_cur(
                cur, user_id=user_id, request_key=request_key
            )
            if existing is None:
                return None
            matches_create = (
                comment_id is None
                and str(existing["artifact_id"]) == artifact_id
                and int(existing["seq"]) == 1
            )
            matches_reply = (
                comment_id is not None
                and str(existing["artifact_id"]) == artifact_id
                and str(existing["comment_id"]) == comment_id
                and int(existing["seq"]) > 1
            )
            if not (matches_create or matches_reply):
                raise SharedCommentConflict(
                    "request_key_conflict",
                    "request_key is already used on another comment",
                )
            return await _read_comment_in_cur(
                cur, artifact_id, str(existing["comment_id"])
            )


async def get_published_entry_path(
    artifact_id: str, version_seq: int, *, fallback: str | None = None
) -> str:
    """Read the entry path recorded for ``version_seq`` of ``artifact_id``."""
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT entry_path
                  FROM artifact_versions
                 WHERE artifact_id = %s::uuid AND seq = %s
                """,
                (artifact_id, int(version_seq)),
            )
            row = await cur.fetchone()
    if row is not None and row.get("entry_path"):
        return str(row["entry_path"])
    return str(fallback or "")


async def get_comment(
    artifact_id: str, comment_id: str
) -> SharedFileComment | None:
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            return await _read_comment_in_cur(cur, artifact_id, comment_id)


async def list_comments(artifact_id: str) -> list[SharedFileComment]:
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {_COMMENT_COLUMNS}
                  FROM dalton_shared_file_comments c
                 WHERE c.artifact_id = %s::uuid
                 ORDER BY c.number
                """,
                (artifact_id,),
            )
            rows = await cur.fetchall()
            ids = [str(r["comment_id"]) for r in rows]
            grouped = await _load_messages_for_comments(cur, ids)
            return [_row_to_comment(r, grouped.get(str(r["comment_id"]), ())) for r in rows]


async def count_open_comments_by_artifact(
    artifact_ids: Sequence[str],
) -> dict[str, int]:
    """Return open comment counts keyed by ``artifact_id`` in a single query."""
    clean_ids = list(dict.fromkeys(str(aid).strip() for aid in artifact_ids if aid))
    if not clean_ids:
        return {}
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT artifact_id::text AS artifact_id,
                       COUNT(*)::int AS open_count
                  FROM dalton_shared_file_comments
                 WHERE artifact_id = ANY(%s::uuid[])
                   AND status = 'open'
                 GROUP BY artifact_id
                """,
                (clean_ids,),
            )
            return {
                str(row["artifact_id"]): int(row["open_count"])
                for row in await cur.fetchall()
            }


async def _insert_agent_message_in_cur(
    cur: Any,
    *,
    agent_message_id: str,
    comment_id: str,
    seq: int,
    caller_id: str,
    writer_name: str | None,
    attempt_id: str,
    model_name: str | None,
    reasoning_effort: str | None,
) -> None:
    await cur.execute(
        """
        INSERT INTO dalton_shared_file_comment_messages (
            message_id, comment_id, seq, author, body,
            written_by_user_id, written_by_name,
            asked_agent, attempt_id, model_name,
            reasoning_effort, run_status
        )
        VALUES (
            %s::uuid, %s::uuid, %s, 'agent', '',
            %s, %s,
            FALSE, %s::uuid, %s,
            %s, 'in_progress'
        )
        """,
        (
            agent_message_id,
            comment_id,
            int(seq),
            caller_id,
            writer_name,
            attempt_id,
            model_name,
            reasoning_effort,
        ),
    )


async def create_comment_tx(
    *,
    artifact_id: str,
    caller_id: str,
    anchor: dict[str, Any],
    body: str,
    title: str | None = None,
    request_key: str | None = None,
    user_message_id: str | None = None,
    asked_agent: bool = False,
    agent_message_id: str | None = None,
    attempt_id: str | None = None,
    model_name: str | None = None,
    reasoning_effort: str | None = None,
    expected_version_seq: int | None = None,
    before_write: Callable[[], None] | None = None,
) -> tuple[SharedDocumentRecord, SharedFileComment, str]:
    try:
        async with get_db_connection() as conn:
            async with conn.transaction():
                async with conn.cursor(row_factory=dict_row) as cur:
                    link_row, doc, live_tier = await _lock_share_link_and_verify_in_cur(
                        cur, artifact_id=artifact_id, viewer_id=caller_id
                    )
                    if request_key is not None:
                        existing = await _find_by_request_key_in_cur(
                            cur, user_id=caller_id, request_key=request_key
                        )
                        if existing is not None:
                            if (
                                str(existing["artifact_id"]) == artifact_id
                                and int(existing["seq"]) == 1
                            ):
                                loaded = await _read_comment_in_cur(
                                    cur, artifact_id, str(existing["comment_id"])
                                )
                                if loaded is not None:
                                    return doc, loaded, live_tier
                            raise SharedCommentConflict(
                                "request_key_conflict",
                                "request_key is already used on another comment",
                            )
                    if (
                        expected_version_seq is not None
                        and int(doc.published_seq) != int(expected_version_seq)
                    ):
                        raise SharedCommentConflict(
                            "file_version_changed",
                            "The published file version changed while preparing your question",
                        )
                    if before_write is not None:
                        before_write()

                    version_seq = int(doc.published_seq)
                    await cur.execute(
                        """
                        SELECT entry_path
                          FROM artifact_versions
                         WHERE artifact_id = %s::uuid AND seq = %s
                        """,
                        (artifact_id, version_seq),
                    )
                    ver_row = await cur.fetchone()
                    entry_path = str(
                        (ver_row.get("entry_path") if ver_row else None)
                        or doc.entry_path
                        or link_row.get("path")
                        or ""
                    )

                    await cur.execute(
                        """
                        SELECT sha256
                          FROM artifact_version_files
                         WHERE artifact_id = %s::uuid
                           AND seq = %s
                           AND path = %s
                        """,
                        (artifact_id, version_seq, entry_path),
                    )
                    file_row = await cur.fetchone()
                    file_sha256 = (
                        str(file_row["sha256"])
                        if file_row is not None and file_row.get("sha256")
                        else None
                    )

                    await cur.execute(
                        """
                        SELECT COALESCE(MAX(number), 0) + 1 AS next_number
                          FROM dalton_shared_file_comments
                         WHERE artifact_id = %s::uuid
                        """,
                        (artifact_id,),
                    )
                    next_number = int((await cur.fetchone())["next_number"])
                    writer_name = await _lookup_user_name_in_cur(cur, caller_id)

                    await cur.execute(
                        """
                        INSERT INTO dalton_shared_file_comments (
                            artifact_id, number, version_seq, path, file_sha256,
                            title, anchor, status, created_by_user_id, created_by_name
                        )
                        VALUES (
                            %s::uuid, %s, %s, %s, %s,
                            %s, %s, 'open', %s, %s
                        )
                        RETURNING comment_id::text AS comment_id
                        """,
                        (
                            artifact_id,
                            next_number,
                            version_seq,
                            entry_path,
                            file_sha256,
                            clip_title(title),
                            SafeJson(anchor),
                            caller_id,
                            writer_name,
                        ),
                    )
                    comment_id = str((await cur.fetchone())["comment_id"])
                    await cur.execute(
                        """
                        INSERT INTO dalton_shared_file_comment_messages (
                            message_id, comment_id, seq, author, body,
                            written_by_user_id, written_by_name,
                            request_key, asked_agent
                        )
                        VALUES (
                            COALESCE(%s::uuid, gen_random_uuid()), %s::uuid, 1, 'user', %s,
                            %s, %s,
                            %s::uuid, %s
                        )
                        """,
                        (
                            user_message_id,
                            comment_id,
                            body,
                            caller_id,
                            writer_name,
                            request_key,
                            bool(asked_agent),
                        ),
                    )
                    if asked_agent and agent_message_id and attempt_id:
                        await _insert_agent_message_in_cur(
                            cur,
                            agent_message_id=agent_message_id,
                            comment_id=comment_id,
                            seq=2,
                            caller_id=caller_id,
                            writer_name=writer_name,
                            attempt_id=attempt_id,
                            model_name=model_name,
                            reasoning_effort=reasoning_effort,
                        )
                    created = await _read_comment_in_cur(cur, artifact_id, comment_id)
                    if created is None:
                        raise RuntimeError(f"Comment {comment_id} missing after insert")
                    return doc, created, live_tier
    except psycopg.errors.UniqueViolation as exc:
        constraint = getattr(getattr(exc, "diag", None), "constraint_name", "")
        if constraint == "uq_dalton_sfcm_request_key":
            raise SharedCommentConflict(
                "request_key_conflict",
                "request_key is already used on another comment",
            ) from None
        if constraint == "uq_dalton_sfcm_active_run":
            raise SharedCommentConflict(
                "agent_run_in_progress",
                "An agent reply is already in progress on this comment",
            ) from None
        raise


async def add_message_tx(
    *,
    artifact_id: str,
    comment_id: str,
    caller_id: str,
    body: str,
    request_key: str | None = None,
    user_message_id: str | None = None,
    asked_agent: bool = False,
    agent_message_id: str | None = None,
    attempt_id: str | None = None,
    model_name: str | None = None,
    reasoning_effort: str | None = None,
    expected_version_seq: int | None = None,
    before_write: Callable[[], None] | None = None,
) -> tuple[SharedDocumentRecord, SharedFileComment, str]:
    try:
        async with get_db_connection() as conn:
            async with conn.transaction():
                async with conn.cursor(row_factory=dict_row) as cur:
                    _link_row, doc, live_tier = await _lock_share_link_and_verify_in_cur(
                        cur, artifact_id=artifact_id, viewer_id=caller_id
                    )
                    comment = await _lock_comment_in_cur(
                        cur, artifact_id=artifact_id, comment_id=comment_id
                    )
                    if request_key is not None:
                        existing = await _find_by_request_key_in_cur(
                            cur, user_id=caller_id, request_key=request_key
                        )
                        if existing is not None:
                            if (
                                str(existing["artifact_id"]) == artifact_id
                                and str(existing["comment_id"]) == comment_id
                                and int(existing["seq"]) > 1
                            ):
                                return doc, comment, live_tier
                            raise SharedCommentConflict(
                                "request_key_conflict",
                                "request_key is already used on another comment",
                            )
                    if (
                        expected_version_seq is not None
                        and int(doc.published_seq) != int(expected_version_seq)
                    ):
                        raise SharedCommentConflict(
                            "file_version_changed",
                            "The published file version changed while preparing your question",
                        )
                    if asked_agent and any(
                        m.author == "agent" and m.run_status == "in_progress"
                        for m in comment.messages
                    ):
                        raise SharedCommentConflict(
                            "agent_run_in_progress",
                            "An agent reply is already in progress on this comment",
                        )
                    if before_write is not None:
                        before_write()

                    writer_name = await _lookup_user_name_in_cur(cur, caller_id)
                    next_seq = max((m.seq for m in comment.messages), default=0) + 1
                    await cur.execute(
                        """
                        INSERT INTO dalton_shared_file_comment_messages (
                            message_id, comment_id, seq, author, body,
                            written_by_user_id, written_by_name,
                            request_key, asked_agent
                        )
                        VALUES (
                            COALESCE(%s::uuid, gen_random_uuid()), %s::uuid, %s, 'user', %s,
                            %s, %s,
                            %s::uuid, %s
                        )
                        """,
                        (
                            user_message_id,
                            comment_id,
                            next_seq,
                            body,
                            caller_id,
                            writer_name,
                            request_key,
                            bool(asked_agent),
                        ),
                    )
                    if asked_agent and agent_message_id and attempt_id:
                        await _insert_agent_message_in_cur(
                            cur,
                            agent_message_id=agent_message_id,
                            comment_id=comment_id,
                            seq=next_seq + 1,
                            caller_id=caller_id,
                            writer_name=writer_name,
                            attempt_id=attempt_id,
                            model_name=model_name,
                            reasoning_effort=reasoning_effort,
                        )
                    if comment.status == "resolved":
                        await cur.execute(
                            """
                            UPDATE dalton_shared_file_comments
                               SET status = 'open',
                                   resolved_at = NULL,
                                   updated_at = NOW()
                             WHERE comment_id = %s::uuid
                               AND artifact_id = %s::uuid
                            """,
                            (comment_id, artifact_id),
                        )
                    else:
                        await cur.execute(
                            """
                            UPDATE dalton_shared_file_comments
                               SET updated_at = NOW()
                             WHERE comment_id = %s::uuid
                               AND artifact_id = %s::uuid
                            """,
                            (comment_id, artifact_id),
                        )
                    updated = await _read_comment_in_cur(cur, artifact_id, comment_id)
                    if updated is None:
                        raise SharedCommentNotFound(comment_id)
                    return doc, updated, live_tier
    except psycopg.errors.UniqueViolation as exc:
        constraint = getattr(getattr(exc, "diag", None), "constraint_name", "")
        if constraint == "uq_dalton_sfcm_request_key":
            raise SharedCommentConflict(
                "request_key_conflict",
                "request_key is already used on another comment",
            ) from None
        if constraint == "uq_dalton_sfcm_active_run":
            raise SharedCommentConflict(
                "agent_run_in_progress",
                "An agent reply is already in progress on this comment",
            ) from None
        raise


async def edit_message_tx(
    *,
    artifact_id: str,
    comment_id: str,
    message_id: str,
    caller_id: str,
    body: str,
    check_edit: Callable[[SharedFileComment, str, str], None],
) -> tuple[SharedDocumentRecord, SharedFileComment, str]:
    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                _link_row, doc, live_tier = await _lock_share_link_and_verify_in_cur(
                    cur, artifact_id=artifact_id, viewer_id=caller_id
                )
                comment = await _lock_comment_in_cur(
                    cur, artifact_id=artifact_id, comment_id=comment_id
                )
                check_edit(comment, message_id, caller_id)
                await cur.execute(
                    """
                    UPDATE dalton_shared_file_comment_messages
                       SET body = %s,
                           updated_at = NOW()
                     WHERE message_id = %s::uuid
                       AND comment_id = %s::uuid
                    """,
                    (body, message_id, comment_id),
                )
                if int(cur.rowcount or 0) == 0:
                    raise SharedCommentNotFound(message_id)
                await cur.execute(
                    """
                    UPDATE dalton_shared_file_comments
                       SET updated_at = NOW()
                     WHERE comment_id = %s::uuid
                       AND artifact_id = %s::uuid
                    """,
                    (comment_id, artifact_id),
                )
                updated = await _read_comment_in_cur(cur, artifact_id, comment_id)
                if updated is None:
                    raise SharedCommentNotFound(comment_id)
                return doc, updated, live_tier


async def update_status_tx(
    *,
    artifact_id: str,
    comment_id: str,
    caller_id: str,
    status: Literal["open", "resolved"],
    check_resolve: Callable[[SharedDocumentRecord, SharedFileComment, str], None],
) -> tuple[SharedDocumentRecord, SharedFileComment, str]:
    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                _link_row, doc, live_tier = await _lock_share_link_and_verify_in_cur(
                    cur, artifact_id=artifact_id, viewer_id=caller_id
                )
                comment = await _lock_comment_in_cur(
                    cur, artifact_id=artifact_id, comment_id=comment_id
                )
                check_resolve(doc, comment, live_tier)
                if status == "resolved":
                    await cur.execute(
                        """
                        UPDATE dalton_shared_file_comments
                           SET status = 'resolved',
                               resolved_at = COALESCE(resolved_at, NOW()),
                               updated_at = NOW()
                         WHERE comment_id = %s::uuid
                           AND artifact_id = %s::uuid
                        """,
                        (comment_id, artifact_id),
                    )
                else:
                    await cur.execute(
                        """
                        UPDATE dalton_shared_file_comments
                           SET status = 'open',
                               resolved_at = NULL,
                               updated_at = NOW()
                         WHERE comment_id = %s::uuid
                           AND artifact_id = %s::uuid
                        """,
                        (comment_id, artifact_id),
                    )
                updated = await _read_comment_in_cur(cur, artifact_id, comment_id)
                if updated is None:
                    raise SharedCommentNotFound(comment_id)
                return doc, updated, live_tier


async def delete_comment_tx(
    *,
    artifact_id: str,
    comment_id: str,
    caller_id: str,
    check_delete: Callable[[SharedDocumentRecord, SharedFileComment, str], None],
) -> list[tuple[str, str]]:
    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                _link_row, doc, live_tier = await _lock_share_link_and_verify_in_cur(
                    cur, artifact_id=artifact_id, viewer_id=caller_id
                )
                comment = await _lock_comment_in_cur(
                    cur, artifact_id=artifact_id, comment_id=comment_id
                )
                check_delete(doc, comment, live_tier)
                active_runs = [
                    (m.message_id, m.attempt_id)
                    for m in comment.messages
                    if m.author == "agent" and m.run_status == "in_progress" and m.attempt_id
                ]
                await cur.execute(
                    """
                    DELETE FROM dalton_shared_file_comments
                     WHERE comment_id = %s::uuid
                       AND artifact_id = %s::uuid
                    """,
                    (comment_id, artifact_id),
                )
                if int(cur.rowcount or 0) == 0:
                    raise SharedCommentNotFound(comment_id)
                return active_runs
