"""In-place personal Drive handover for member transfer (``transfer_to_admin``).

Moves a departing member's live personal Drive entries, versions, memos, memo
events/changes, comment records and in-flight upload rows into the recipient
admin's personal Drive inside the caller's transaction, then deletes the source
``drive_spaces`` row as the single "handover complete" marker.

Lock order (consistent with ``transfer_db``, ``retire_source_user``, and
``writes._locked``):
1. Caller-held locks: ``dalton_supabase_sync`` / ``account`` (retire only),
   ``dalton_user_roles`` (recipient), ``dalton_member_removals``,
   ``stand_in`` (transfer_db only), ``lock_user_automations`` (transfer_db only),
   ``lock_user_writes(actor)`` (taken by ``transfer_db`` or
   ``get_or_create_home_workspace``), ``workspaces``.
2. ``drive_spaces`` rows (source and destination personal spaces) locked together
   in ascending UUID order (``ORDER BY space_id FOR UPDATE``), matching
   ``writes._locked``.
3. ``drive_uploads``, ``drive_contents``, ``drive_entries``, ``drive_versions``,
   ``drive_memos``, ``drive_memo_events``, ``drive_memo_changes``,
   ``share_links``, ``artifact_comments``, ``artifact_comment_reads``.

Nothing in ``src/server/database/drive/`` takes any level-1 lock while holding
a ``drive_spaces`` lock, and locking both spaces in ascending UUID order avoids
deadlocks with ``writes.locked`` and ``writes.locked_all``.

Because the caller owns the transaction, it must call
``drive_feed.announce(summary.target_space_id)`` after commit.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Any

from psycopg.rows import dict_row

from src.dalton.database import member_content_sql as content_sql
from src.server.database.drive import copies, retention
from src.server.database.drive.keys import (
    MAX_SEGMENT_BYTES,
    check,
    normalize,
    path_bytes,
    path_key,
    split_path,
)
from src.server.database.drive.records import DriveError, Limits
from src.server.database.drive.trash import NAMES_TRIED, _cut, beside
from src.server.database.drive.writes import Tx
from src.server.database.workspace import get_or_create_home_workspace

# ``retention.reconcile`` and ``Tx.seq`` never consult quota limits; transferring
# into an over-quota recipient space must always succeed.
_TRANSFER_LIMITS = Limits(
    max_space_bytes=None,
    max_entries=0,
    max_trash_bytes=None,
    max_file_bytes=0,
    max_request_bytes=0,
    allowance_bytes=None,
)

_ROOT_PREFIX = "来自 "
_FALLBACK_LABEL = "成员"


@dataclass(frozen=True)
class DriveTransferSummary:
    """Summary returned by :func:`transfer_member_drive`."""

    moved_files: int = 0
    aborted_uploads: int = 0
    target_space_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "moved_files": self.moved_files,
            "aborted_uploads": self.aborted_uploads,
            "target_space_id": self.target_space_id,
        }


def _sanitize_member_root(member_label: str) -> str:
    """Build a legal single-segment ``来自 <member>`` folder name per ``keys.check``."""
    raw = unicodedata.normalize("NFC", str(member_label or ""))
    cleaned = "".join(
        " "
        if ch == "/" or unicodedata.category(ch) == "Cc" or ("\ud800" <= ch <= "\udfff")
        else ch
        for ch in raw
    )
    cleaned = " ".join(cleaned.split())
    if not cleaned or cleaned in (".", ".."):
        cleaned = _FALLBACK_LABEL
    budget = MAX_SEGMENT_BYTES - path_bytes(_ROOT_PREFIX) - path_bytes(f" ({NAMES_TRIED})")
    short = _cut(cleaned, budget).strip(" ") or _FALLBACK_LABEL
    if short in (".", ".."):
        short = _FALLBACK_LABEL
    return normalize(f"{_ROOT_PREFIX}{short}")


def _entry_id_path(root: str, name: str, entry_id: str, *, folder: bool) -> str:
    """Fallback path under ``root`` using ``entry_id`` plus any extension that fits."""
    _, dot, ext = name.rpartition(".")
    suffix = f"{dot}{ext}" if (not folder and dot) else ""
    if suffix and path_bytes(suffix) > MAX_SEGMENT_BYTES - path_bytes(entry_id):
        suffix = ""
    return normalize(f"{root}/{entry_id}{suffix}")


def _pick_free_path(
    candidate: str,
    used_keys: set[str],
    *,
    folder: bool,
    fallback: tuple[str, str, str] | None = None,
) -> str:
    """Return ``candidate`` or the first free ``beside`` variant not in ``used_keys``.

    When ``fallback`` (``root, name, entry_id``) is given and ``beside`` cannot fit
    a suffix or exhausts candidates, place the entry under ``root`` named by its ID.
    """
    if path_key(candidate) not in used_keys:
        return candidate
    for n in range(2, NAMES_TRIED + 1):
        try:
            alt = beside(candidate, n, folder=folder)
        except DriveError:
            if fallback is not None:
                return _entry_id_path(fallback[0], fallback[1], fallback[2], folder=folder)
            raise
        if path_key(alt) not in used_keys:
            return alt
    if fallback is not None:
        return _entry_id_path(fallback[0], fallback[1], fallback[2], folder=folder)
    raise DriveError("exists", f"No free name beside {candidate}")


def _plan_entry_paths(
    root: str, entries: list[dict[str, Any]]
) -> list[tuple[str, str, str, str, str]]:
    """Compute ``(entry_id, path, path_key, parent, name)`` for every live entry.

    Entries whose prefixed path satisfies ``keys.check`` keep their relative tree
    under ``root`` and reserve their keys first; entries that grow past
    ``MAX_DEPTH`` or ``MAX_PATH_BYTES`` are placed at a free, legal name directly
    under ``root``.
    """
    used_keys: set[str] = {path_key(root)}
    planned: dict[str, tuple[str, str, str, str]] = {}
    deferred: list[dict[str, Any]] = []

    for row in entries:
        candidate = f"{root}/{row['path']}"
        try:
            norm = normalize(candidate)
        except DriveError:
            deferred.append(row)
            continue
        key = path_key(norm)
        if key in used_keys:
            deferred.append(row)
            continue
        used_keys.add(key)
        parent, name = split_path(norm)
        planned[row["entry_id"]] = (norm, key, parent, name)

    for row in deferred:
        base = normalize(f"{root}/{row['name']}")
        chosen = _pick_free_path(
            base,
            used_keys,
            folder=(row["kind"] == "folder"),
            fallback=(root, row["name"], row["entry_id"]),
        )
        used_keys.add(path_key(chosen))
        parent, name = split_path(chosen)
        planned[row["entry_id"]] = (chosen, path_key(chosen), parent, name)

    return [(row["entry_id"], *planned[row["entry_id"]]) for row in entries]


async def _ensure_personal_space(conn: Any, cur: Any, user_id: str) -> str:
    await cur.execute(
        "INSERT INTO drive_spaces (kind, user_id) VALUES ('personal', %s)"
        " ON CONFLICT (user_id) WHERE kind = 'personal' DO NOTHING",
        (user_id,),
    )
    ids = await content_sql.select_personal_drive_spaces(conn, user_id)
    if not ids:
        raise RuntimeError(f"no personal drive space created for {user_id}")
    return ids[0]


async def _space_activity(cur: Any, space_id: str) -> tuple[bool, bool]:
    await cur.execute(
        """
        SELECT
            EXISTS (
                SELECT 1 FROM drive_entries
                WHERE space_id = %s::uuid AND deleted_at IS NULL
            ) AS has_live,
            EXISTS (
                SELECT 1 FROM drive_uploads
                WHERE space_id = %s::uuid AND NOT cleaned
            ) AS has_uploads
        """,
        (space_id, space_id),
    )
    row = await cur.fetchone()
    return bool(row["has_live"]), bool(row["has_uploads"])


async def transfer_member_drive(
    conn: Any,
    *,
    target_user_id: str,
    actor_user_id: str,
    member_label: str,
) -> DriveTransferSummary:
    """Move ``target_user_id``'s personal Drive into ``actor_user_id``'s inside ``conn``.

    Idempotent: returns an empty summary when the source has no personal Drive space.
    Always deletes the source ``drive_spaces`` row in the same transaction when done,
    so later saves into the source space fail explicitly and reruns are no-ops.
    """
    target = str(target_user_id)
    actor = str(actor_user_id)

    async with conn.cursor(row_factory=dict_row) as cur:
        src_ids = await content_sql.select_personal_drive_spaces(conn, target)
        if not src_ids:
            return DriveTransferSummary()
        src_space_id = src_ids[0]

        dst_ids = await content_sql.select_personal_drive_spaces(conn, actor)
        dst_space_id = dst_ids[0] if dst_ids else None
        pre_live, pre_uploads = await _space_activity(cur, src_space_id)

        # Level-1 setup (Home workspace + destination personal space) before locking
        # any drive_spaces row, preserving strict lock order.
        home_id: str | None = None
        if pre_live:
            home = await get_or_create_home_workspace(actor, conn=conn)
            home_id = str(home["workspace_id"])
        if dst_space_id is None and (pre_live or pre_uploads):
            dst_space_id = await _ensure_personal_space(conn, cur, actor)

        # Level-2 locks: both spaces in ascending UUID order (same as writes._locked).
        lock_ids = sorted({src_space_id, dst_space_id} if dst_space_id else {src_space_id})
        await cur.execute(
            "SELECT space_id::text AS space_id, folder FROM drive_spaces"
            " WHERE space_id = ANY(%s::uuid[]) ORDER BY space_id FOR UPDATE",
            (lock_ids,),
        )
        folders = {row["space_id"]: row["folder"] for row in await cur.fetchall()}
        if src_space_id not in folders:
            return DriveTransferSummary()
        if dst_space_id is not None and dst_space_id not in folders:
            raise RuntimeError(
                "destination personal Drive changed during transfer; retrying"
            )

        # Abort active uploads first so mark_done refuses any in-flight completion.
        await cur.execute(
            """
            UPDATE drive_uploads
            SET state = 'aborted',
                lease_token = NULL,
                lease_until = NULL,
                updated_at = now()
            WHERE space_id = %s::uuid
              AND state IN ('uploading', 'verifying')
            """,
            (src_space_id,),
        )
        aborted_uploads = max(0, int(cur.rowcount or 0))

        await cur.execute(
            """
            SELECT entry_id::text AS entry_id, path, name, kind
            FROM drive_entries
            WHERE space_id = %s::uuid AND deleted_at IS NULL
            ORDER BY array_length(string_to_array(path, '/'), 1), path
            """,
            (src_space_id,),
        )
        live_entries = list(await cur.fetchall())

        await cur.execute(
            "SELECT EXISTS ("
            " SELECT 1 FROM drive_uploads WHERE space_id = %s::uuid AND NOT cleaned"
            ") AS has_uploads",
            (src_space_id,),
        )
        has_uploads = bool((await cur.fetchone())["has_uploads"])

        if live_entries and home_id is None:
            raise RuntimeError("source personal Drive gained live entries during transfer; retrying")
        if (live_entries or has_uploads) and dst_space_id is None:
            raise RuntimeError("source personal Drive changed during transfer; retrying")

        # Rebind uncleaned upload rows (including aborted ones) so cleanup keeps
        # running after the source space row is deleted.
        if has_uploads:
            assert dst_space_id is not None
            await cur.execute(
                "UPDATE drive_uploads SET space_id = %s::uuid, updated_at = now()"
                " WHERE space_id = %s::uuid AND NOT cleaned",
                (dst_space_id, src_space_id),
            )

        moved_files = 0
        if live_entries:
            assert dst_space_id is not None and home_id is not None
            live_ids = [row["entry_id"] for row in live_entries]
            moved_files = sum(1 for row in live_entries if row["kind"] == "file")
            dst_tx = Tx(cur, dst_space_id, _TRANSFER_LIMITS, folders[dst_space_id])
            dst_seq = await dst_tx.seq()

            await cur.execute(
                "SELECT DISTINCT sha256 FROM drive_versions"
                " WHERE space_id = %s::uuid AND entry_id = ANY(%s::uuid[])",
                (src_space_id, live_ids),
            )
            shas = sorted({row["sha256"] for row in await cur.fetchall()})
            if shas:
                # Reuses upstream _CONTENTS_SQL merge semantics (DB text wins, released_at
                # cleared) while preserving source blob_user_id via owner=None.
                await cur.execute(
                    copies._CONTENTS_SQL,
                    {
                        "src": src_space_id,
                        "dst": dst_space_id,
                        "shas": shas,
                        "owner": None,
                    },
                )

            await cur.execute(
                "SELECT path_key FROM drive_entries"
                " WHERE space_id = %s::uuid AND deleted_at IS NULL AND parent = ''",
                (dst_space_id,),
            )
            top_keys = {row["path_key"] for row in await cur.fetchall()}
            base_root = _sanitize_member_root(member_label)
            root = _pick_free_path(base_root, top_keys, folder=True)
            check(root)

            await cur.execute(
                """
                INSERT INTO drive_entries
                    (space_id, path, path_key, parent, name, kind, changed_seq)
                VALUES (%s::uuid, %s, %s, '', %s, 'folder', %s)
                """,
                (dst_space_id, root, path_key(root), root, dst_seq),
            )

            # An auto-update publish holds the link's row: let one under way land first.
            await cur.execute(
                "SELECT 1 FROM share_links"
                " WHERE kind = 'drive_link' AND drive_entry_id = ANY(%s::uuid[])"
                " ORDER BY artifact_id FOR UPDATE",
                (live_ids,),
            )
            # Translate auto-update link watermarks before overwriting changed_seq:
            # already-behind files reset to 0, caught-up ones advance to dst_seq.
            await cur.execute(
                """
                UPDATE artifact_version_files f
                SET drive_seq = CASE
                    WHEN e.changed_seq > f.drive_seq THEN 0
                    ELSE %(dst_seq)s
                END
                FROM drive_entries e
                WHERE f.drive_entry_id = e.entry_id
                  AND e.space_id = %(src)s::uuid
                  AND e.entry_id = ANY(%(ids)s::uuid[])
                  AND f.drive_seq IS NOT NULL
                """,
                {"src": src_space_id, "ids": live_ids, "dst_seq": dst_seq},
            )

            relocated = _plan_entry_paths(root, live_entries)
            await cur.execute(
                """
                UPDATE drive_entries e
                SET space_id = %(dst)s::uuid,
                    path = u.path,
                    path_key = u.key,
                    parent = u.parent,
                    name = u.name,
                    changed_seq = %(seq)s
                FROM unnest(
                    %(ids)s::uuid[],
                    %(paths)s::text[],
                    %(keys)s::text[],
                    %(parents)s::text[],
                    %(names)s::text[]
                ) AS u(id, path, key, parent, name)
                WHERE e.entry_id = u.id
                """,
                {
                    "dst": dst_space_id,
                    "seq": dst_seq,
                    "ids": [r[0] for r in relocated],
                    "paths": [r[1] for r in relocated],
                    "keys": [r[2] for r in relocated],
                    "parents": [r[3] for r in relocated],
                    "names": [r[4] for r in relocated],
                },
            )

            await cur.execute(
                "UPDATE drive_versions SET space_id = %s::uuid"
                " WHERE space_id = %s::uuid AND entry_id = ANY(%s::uuid[])",
                (dst_space_id, src_space_id, live_ids),
            )
            await cur.execute(
                """
                UPDATE drive_memos
                SET space_id = %s::uuid,
                    aside_key = NULL,
                    aside_command = NULL,
                    aside_at = NULL
                WHERE space_id = %s::uuid AND entry_id = ANY(%s::uuid[])
                """,
                (dst_space_id, src_space_id, live_ids),
            )
            await cur.execute(
                "UPDATE drive_memo_events SET space_id = %s::uuid"
                " WHERE space_id = %s::uuid AND entry_id = ANY(%s::uuid[])",
                (dst_space_id, src_space_id, live_ids),
            )
            await cur.execute(
                """
                UPDATE drive_memo_changes
                SET space_id = %s::uuid,
                    ended_at = COALESCE(ended_at, now())
                WHERE space_id = %s::uuid AND entry_id = ANY(%s::uuid[])
                """,
                (dst_space_id, src_space_id, live_ids),
            )

            # Rebind comment records to admin's Home; drive_link rows stay put and
            # automatically resolve to the admin via OWNER_SQL.
            await cur.execute(
                """
                UPDATE share_links
                SET workspace_id = %s::uuid
                WHERE kind = 'drive' AND drive_entry_id = ANY(%s::uuid[])
                """,
                (home_id, live_ids),
            )
            await cur.execute(
                """
                UPDATE artifact_comments c
                SET user_id = %s
                FROM share_links l
                WHERE c.artifact_id = l.artifact_id
                  AND l.kind = 'drive'
                  AND l.drive_entry_id = ANY(%s::uuid[])
                  AND c.user_id = %s
                """,
                (actor, live_ids, target),
            )
            await cur.execute(
                """
                INSERT INTO artifact_comment_reads (comment_id, user_id, read_through, updated_at)
                SELECT r.comment_id, %s, r.read_through, r.updated_at
                FROM artifact_comment_reads r
                JOIN artifact_comments c ON c.comment_id = r.comment_id
                JOIN share_links l ON l.artifact_id = c.artifact_id
                WHERE l.kind = 'drive'
                  AND l.drive_entry_id = ANY(%s::uuid[])
                  AND r.user_id = %s
                ON CONFLICT (comment_id, user_id) DO UPDATE
                SET read_through = GREATEST(
                        artifact_comment_reads.read_through, EXCLUDED.read_through
                    ),
                    updated_at = GREATEST(
                        artifact_comment_reads.updated_at, EXCLUDED.updated_at
                    )
                """,
                (actor, live_ids, target),
            )
            await cur.execute(
                """
                DELETE FROM artifact_comment_reads r
                USING artifact_comments c, share_links l
                WHERE r.comment_id = c.comment_id
                  AND c.artifact_id = l.artifact_id
                  AND l.kind = 'drive'
                  AND l.drive_entry_id = ANY(%s::uuid[])
                  AND r.user_id = %s
                """,
                (live_ids, target),
            )

            await retention.reconcile(dst_tx)

        # Deleting the source space marks handover complete and cascades trashed/tombstone
        # rows, unmigrated versions, and space-local caches.
        await cur.execute(
            "DELETE FROM drive_spaces WHERE space_id = %s::uuid",
            (src_space_id,),
        )

    return DriveTransferSummary(
        moved_files=moved_files,
        aborted_uploads=aborted_uploads,
        target_space_id=dst_space_id if live_entries else None,
    )


__all__ = ["DriveTransferSummary", "transfer_member_drive"]
