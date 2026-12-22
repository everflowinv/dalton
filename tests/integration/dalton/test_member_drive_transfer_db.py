"""Real PostgreSQL tests for personal Drive handover on member deletion."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from contextlib import ExitStack, asynccontextmanager
from typing import Any
from unittest.mock import create_autospec, patch

import psycopg
import pytest
import pytest_asyncio
from psycopg.rows import dict_row, tuple_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

import src.dalton.database.member_content_sql as content_sql
import src.dalton.database.member_drive_transfer as drive_transfer
import src.dalton.database.member_purge_sql as purge_sql
import src.dalton.services.member_transfer as transfer_mod
import src.server.database.pool as pool_mod
from src.server.database.artifacts.records import BEHIND, OWNER_SQL
from src.server.database.blob_keys import REFERENCED_SQL
from src.server.database.drive import reads, writes
from src.server.database.drive import uploads as drive_uploads
from src.server.database.drive.keys import MAX_DEPTH, path_depth, path_key, split_path
from src.server.database.drive.records import Actor, DriveError, Limits
from src.server.database.home_workspace import get_home_workspace_id

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def live_conn(test_db_uri: str, dalton_schema, patched_get_db_connection):
    _ = dalton_schema
    local_pool = AsyncConnectionPool(
        conninfo=test_db_uri,
        min_size=2,
        max_size=8,
        check=AsyncConnectionPool.check_connection,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": tuple_row},
        open=False,
    )
    await local_pool.open()
    await local_pool.wait()

    @asynccontextmanager
    async def _live_conn(conn: Any = None):
        if conn is not None:
            yield conn
            return
        async with local_pool.connection(timeout=15) as owned:
            try:
                yield owned
            finally:
                if owned.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                    await owned.rollback()

    import sys

    targets = {patched_get_db_connection, pool_mod.get_db_connection}
    holders = [
        module
        for name, module in list(sys.modules.items())
        if name.startswith(("src.", "harness."))
        and getattr(module, "get_db_connection", None) in targets
    ]
    with ExitStack() as stack:
        for module in holders:
            stack.enter_context(patch.object(module, "get_db_connection", _live_conn))
        try:
            yield _live_conn
        finally:
            await local_pool.close()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def _fetch(live_conn: Any, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    async with live_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(sql, params)
        return list(await cur.fetchall())


async def _seed_user(cur: Any, uid: str, *, tier: str = "internal") -> None:
    await cur.execute(
        "INSERT INTO users (user_id, email, name, auth_provider) VALUES (%s, %s, %s, 'local')",
        (uid, f"{uid}@example.com", uid),
    )
    await cur.execute(
        "INSERT INTO dalton_user_roles (user_id, tier, granted_by) VALUES (%s, %s, 'bootstrap')",
        (uid, tier),
    )


async def _seed_home(cur: Any, uid: str) -> str:
    home_id = get_home_workspace_id(uid)
    await cur.execute(
        "INSERT INTO workspaces (workspace_id, user_id, name, status, is_pinned)"
        " VALUES (%s::uuid, %s, 'Home', 'unbound', TRUE)"
        " ON CONFLICT (workspace_id) DO NOTHING",
        (home_id, uid),
    )
    return home_id


async def _seed_space(cur: Any, uid: str) -> str:
    space_id = str(uuid.uuid4())
    await cur.execute(
        "INSERT INTO drive_spaces (space_id, kind, user_id) VALUES (%s::uuid, 'personal', %s)",
        (space_id, uid),
    )
    return space_id


async def _seed_text_file(
    cur: Any,
    space_id: str,
    owner: str,
    path: str,
    body: bytes,
    *,
    prev_body: bytes | None = None,
    memo: bool = False,
    with_change: bool = False,
    with_aside: bool = False,
) -> tuple[str, str]:
    await cur.execute(
        "UPDATE drive_spaces SET change_seq = change_seq + 1 WHERE space_id = %s::uuid"
        " RETURNING change_seq",
        (space_id,),
    )
    seq_no = (await cur.fetchone())[0]
    parent, name = split_path(path)
    entry_id = str(uuid.uuid4())
    head_seq = 2 if prev_body is not None else 1
    await cur.execute(
        "INSERT INTO drive_entries (entry_id, space_id, path, path_key, parent, name,"
        " kind, head_seq, changed_seq)"
        " VALUES (%s::uuid, %s::uuid, %s, %s, %s, %s, 'file', %s, %s)",
        (entry_id, space_id, path, path_key(path), parent, name, head_seq, seq_no),
    )
    contents = [(1, prev_body)] if prev_body is not None else []
    contents.append((head_seq, body))
    for v_seq, data in contents:
        digest = _sha(data)
        await cur.execute(
            "INSERT INTO drive_contents (space_id, sha256, byte_len, is_text, content)"
            " VALUES (%s::uuid, %s, %s, TRUE, %s)"
            " ON CONFLICT (space_id, sha256) DO NOTHING",
            (space_id, digest, len(data), data),
        )
        await cur.execute(
            "INSERT INTO drive_versions (entry_id, space_id, seq, sha256, byte_len,"
            " content_type, is_text, actor_kind, actor_user_id, via)"
            " VALUES (%s::uuid, %s::uuid, %s, %s, %s, 'text/markdown', TRUE, 'person', %s, 'app')",
            (entry_id, space_id, v_seq, digest, len(data), owner),
        )
    if memo:
        await cur.execute(
            "INSERT INTO drive_memos (entry_id, space_id, is_memo, status, tickers,"
            " kept_through_seq, aside_key, aside_command, aside_at)"
            " VALUES (%s::uuid, %s::uuid, TRUE, 'draft', ARRAY['NVDA'], 1, %s, %s, %s)",
            (
                entry_id,
                space_id,
                path_key(path) if with_aside else None,
                "cmd-1" if with_aside else None,
                "2026-01-01T00:00:00Z" if with_aside else None,
            ),
        )
        await cur.execute(
            "INSERT INTO drive_memo_events (entry_id, space_id, kind, head_seq,"
            " status_after, actor_kind, actor_user_id, via)"
            " VALUES (%s::uuid, %s::uuid, 'mark', 1, 'draft', 'person', %s, 'app')",
            (entry_id, space_id, owner),
        )
        if with_change:
            await cur.execute(
                "INSERT INTO drive_memo_changes (change_id, entry_id, space_id, user_id, reason)"
                " VALUES (%s::uuid, %s::uuid, %s::uuid, %s, 'Update thesis')",
                (str(uuid.uuid4()), entry_id, space_id, owner),
            )
    return entry_id, _sha(body)


async def _seed_upload(
    cur: Any,
    space_id: str,
    owner: str,
    path: str,
    *,
    state: str = "verifying",
) -> tuple[str, str | None]:
    upload_id = str(uuid.uuid4())
    token = str(uuid.uuid4()) if state == "verifying" else None
    await cur.execute(
        """
        INSERT INTO drive_uploads (
            upload_id, space_id, user_id, path, path_key, size, part_size, part_count,
            actor, mode, object_key, store_upload_id, state, lease_token, lease_until,
            expires_at
        )
        VALUES (
            %s::uuid, %s::uuid, %s, %s, %s, 100, 100, 1,
            %s::jsonb, 'direct', %s, 's-up', %s, %s::uuid,
            CASE WHEN %s = 'verifying' THEN now() + interval '5 minutes' END,
            now() + interval '1 day'
        )
        """,
        (
            upload_id,
            space_id,
            owner,
            path,
            path_key(path),
            Jsonb({"kind": "person", "user_id": owner, "via": "app"}),
            f"uploads/{owner}/{upload_id}",
            state,
            token,
            state,
        ),
    )
    return upload_id, token


async def test_drive_transfer_preserves_versions_memos_comments_links_and_search(
    live_conn: Any,
) -> None:
    tag = uuid.uuid4().hex[:8]
    admin = f"mdt-ada-{tag}"
    target = f"mdt-dana-{tag}"
    member_label = "Dana"
    shared_text = b"identical searchable memo body"
    src_only_text = b"only source has this text"
    link_code = f"d{uuid.uuid4().hex[:11]}"

    async with live_conn() as conn, conn.transaction(), conn.cursor() as cur:
        await _seed_user(cur, admin, tier="admin")
        await _seed_user(cur, target, tier="internal")
        admin_home = await _seed_home(cur, admin)
        target_home = await _seed_home(cur, target)
        dst_space = await _seed_space(cur, admin)
        src_space = await _seed_space(cur, target)

        # Admin already has "来自 Dana" folder -> moved folder must suffix to "(2)".
        await cur.execute(
            "INSERT INTO drive_entries (space_id, path, path_key, parent, name, kind, changed_seq)"
            " VALUES (%s::uuid, '来自 Dana', %s, '', '来自 Dana', 'folder', 1)",
            (dst_space, path_key("来自 Dana")),
        )
        # Admin holds shared_text in DB as well.
        await _seed_text_file(cur, dst_space, admin, "existing.md", shared_text)
        # Admin holds src_only_text only as a blob pointer (content IS NULL);
        # source DB text must win on conflict so the migrated file stays searchable.
        src_only_sha = _sha(src_only_text)
        await cur.execute(
            "INSERT INTO drive_contents (space_id, sha256, byte_len, is_text, blob_user_id)"
            " VALUES (%s::uuid, %s, %s, FALSE, %s)",
            (dst_space, src_only_sha, len(src_only_text), admin),
        )
        # Record admin's cursor before transfer for incremental changes read.
        await cur.execute(
            "UPDATE drive_spaces SET change_seq = 10 WHERE space_id = %s::uuid", (dst_space,)
        )

        # Deep folder chain at MAX_DEPTH in source -> prefixed path exceeds MAX_DEPTH.
        deep_segments = [f"d{i}" for i in range(MAX_DEPTH - 1)]
        deep_path = "/".join([*deep_segments, "deep.md"])
        memo_id, _ = await _seed_text_file(
            cur,
            src_space,
            target,
            "thesis.md",
            shared_text,
            prev_body=b"v1 draft",
            memo=True,
            with_change=True,
            with_aside=True,
        )
        deep_id, _ = await _seed_text_file(cur, src_space, target, deep_path, src_only_text)

        # Comment record + comment + reads for both target and admin (admin read is smaller).
        comment_record_id = str(uuid.uuid4())
        await cur.execute(
            "INSERT INTO share_links (code, workspace_id, artifact_id, kind, path,"
            " drive_entry_id, last_comment_number)"
            " VALUES (%s, %s::uuid, %s::uuid, 'drive', %s, %s::uuid, 1)",
            (f"c{uuid.uuid4().hex[:11]}", target_home, comment_record_id, memo_id, memo_id),
        )
        comment_id = str(uuid.uuid4())
        await cur.execute(
            "INSERT INTO artifact_comments (comment_id, artifact_id, user_id, number, path, anchor)"
            " VALUES (%s::uuid, %s::uuid, %s, 1, 'thesis.md', '{}'::jsonb)",
            (comment_id, comment_record_id, target),
        )
        msg_id = str(uuid.uuid4())
        await cur.execute(
            "INSERT INTO artifact_comment_messages (message_id, comment_id, seq, author, body)"
            " VALUES (%s::uuid, %s::uuid, 1, 'user', 'Check Q3 numbers')",
            (msg_id, comment_id),
        )
        await cur.execute(
            "INSERT INTO artifact_comment_reads (comment_id, user_id, read_through)"
            " VALUES (%s::uuid, %s, 5), (%s::uuid, %s, 2)",
            (comment_id, target, comment_id, admin),
        )

        # drive_link stays attached to memo_id with workspace_id IS NULL.
        await cur.execute(
            "INSERT INTO share_links (code, workspace_id, kind, path, drive_entry_id,"
            " audience, files, shared_at, shared_seq, latest_seq)"
            " VALUES (%s, NULL, 'drive_link', %s, %s::uuid, 'organization', ARRAY['.'],"
            " now(), 1, 1)",
            (link_code, memo_id, memo_id),
        )

    before_seq = await reads.cursor(dst_space)

    async with live_conn() as conn, conn.transaction():
        summary = await drive_transfer.transfer_member_drive(
            conn,
            target_user_id=target,
            actor_user_id=admin,
            member_label=member_label,
        )

    assert summary.moved_files == 2
    assert summary.aborted_uploads == 0
    assert summary.target_space_id == dst_space

    # Source space is deleted.
    assert await _fetch(live_conn, "SELECT 1 FROM drive_spaces WHERE space_id = %s::uuid", (src_space,)) == []

    # Incremental read sees migrated entries and new root folder.
    diff = await reads.changes(dst_space, since=before_seq)
    assert diff.resync is False
    assert diff.cursor > before_seq
    moved_paths = {e.entry_id: e.path for e in diff.entries}
    assert moved_paths[memo_id] == "来自 Dana (2)/thesis.md"
    assert moved_paths[deep_id] == "来自 Dana (2)/deep.md"
    assert path_depth(moved_paths[deep_id]) <= MAX_DEPTH

    # Both versions, memo event, memo change (ended_at set), and cleared aside_* stay intact.
    versions = await _fetch(
        live_conn,
        "SELECT space_id::text AS space_id, seq FROM drive_versions WHERE entry_id = %s::uuid ORDER BY seq",
        (memo_id,),
    )
    assert [(r["space_id"], r["seq"]) for r in versions] == [(dst_space, 1), (dst_space, 2)]
    (memo_row,) = await _fetch(
        live_conn,
        "SELECT space_id::text AS space_id, aside_key, aside_command, aside_at"
        " FROM drive_memos WHERE entry_id = %s::uuid",
        (memo_id,),
    )
    assert memo_row["space_id"] == dst_space
    assert memo_row["aside_key"] is None and memo_row["aside_command"] is None and memo_row["aside_at"] is None
    (event_row,) = await _fetch(
        live_conn,
        "SELECT space_id::text AS space_id FROM drive_memo_events WHERE entry_id = %s::uuid",
        (memo_id,),
    )
    assert event_row["space_id"] == dst_space
    (change_row,) = await _fetch(
        live_conn,
        "SELECT space_id::text AS space_id, ended_at FROM drive_memo_changes WHERE entry_id = %s::uuid",
        (memo_id,),
    )
    assert change_row["space_id"] == dst_space and change_row["ended_at"] is not None

    # Text files (same content as admin, and source text replacing admin blob) remain searchable.
    found_texts = await reads.texts(dst_space, [memo_id, deep_id], None, 10, 1024 * 1024)
    assert {entry.entry_id: data for entry, data in found_texts} == {
        memo_id: shared_text,
        deep_id: src_only_text,
    }

    # Comments rebound to admin Home; reads merged with GREATEST; message author untouched.
    (record_row,) = await _fetch(
        live_conn,
        "SELECT workspace_id::text AS wid FROM share_links WHERE artifact_id = %s::uuid",
        (comment_record_id,),
    )
    assert record_row["wid"] == admin_home
    (comment_row,) = await _fetch(
        live_conn,
        "SELECT user_id FROM artifact_comments WHERE comment_id = %s::uuid",
        (comment_id,),
    )
    assert comment_row["user_id"] == admin
    read_rows = await _fetch(
        live_conn,
        "SELECT user_id, read_through FROM artifact_comment_reads WHERE comment_id = %s::uuid",
        (comment_id,),
    )
    assert read_rows == [{"user_id": admin, "read_through": 5}]
    (msg_row,) = await _fetch(
        live_conn,
        "SELECT author, body FROM artifact_comment_messages WHERE message_id = %s::uuid",
        (msg_id,),
    )
    assert msg_row == {"author": "user", "body": "Check Q3 numbers"}

    # drive_link keeps code, audience, revision and resolves owner to admin.
    (link_row,) = await _fetch(
        live_conn,
        f"SELECT code, audience, shared_seq, latest_seq, {OWNER_SQL} AS owner"
        " FROM share_links l WHERE l.code = %s",
        (link_code,),
    )
    assert link_row == {
        "code": link_code,
        "audience": "organization",
        "shared_seq": 1,
        "latest_seq": 1,
        "owner": admin,
    }

    # Repeat execution is a no-op with empty summary.
    async with live_conn() as conn, conn.transaction():
        again = await drive_transfer.transfer_member_drive(
            conn,
            target_user_id=target,
            actor_user_id=admin,
            member_label=member_label,
        )
    assert again == drive_transfer.DriveTransferSummary()


async def test_uploads_aborted_and_rebound_without_live_entries(live_conn: Any) -> None:
    tag = uuid.uuid4().hex[:8]
    admin = f"mdt-u-ada-{tag}"
    target = f"mdt-u-dana-{tag}"

    async with live_conn() as conn, conn.transaction(), conn.cursor() as cur:
        await _seed_user(cur, admin, tier="admin")
        await _seed_user(cur, target, tier="internal")
        src_space = await _seed_space(cur, target)
        up1, _ = await _seed_upload(cur, src_space, target, "a.bin", state="uploading")
        up2, token2 = await _seed_upload(cur, src_space, target, "b.bin", state="verifying")
        up_cleaned, _ = await _seed_upload(cur, src_space, target, "done.bin", state="aborted")
        await cur.execute(
            "UPDATE drive_uploads SET cleaned = TRUE WHERE upload_id = %s::uuid",
            (up_cleaned,),
        )

    async with live_conn() as conn, conn.transaction():
        summary = await drive_transfer.transfer_member_drive(
            conn,
            target_user_id=target,
            actor_user_id=admin,
            member_label="Dana",
        )
        admin_spaces = await content_sql.select_personal_drive_spaces(conn, admin)

    assert summary.moved_files == 0
    assert summary.aborted_uploads == 2
    assert summary.target_space_id is None
    assert len(admin_spaces) == 1
    dst_space = admin_spaces[0]

    rows = await _fetch(
        live_conn,
        "SELECT upload_id::text AS id, space_id::text AS sid, state, lease_token, lease_until"
        " FROM drive_uploads WHERE upload_id = ANY(%s::uuid[]) ORDER BY path",
        ([up1, up2, up_cleaned],),
    )
    assert [r["id"] for r in rows] == [up1, up2]
    for r in rows:
        assert r["sid"] == dst_space
        assert r["state"] == "aborted"
        assert r["lease_token"] is None and r["lease_until"] is None

    # Old lease token cannot commit mark_done.
    async with live_conn() as conn, conn.transaction(), conn.cursor() as cur:
        assert token2 is not None
        assert not await drive_uploads.mark_done(cur, up2, token2, str(uuid.uuid4()))


async def test_over_quota_target_still_receives_transfer(live_conn: Any) -> None:
    tag = uuid.uuid4().hex[:8]
    admin = f"mdt-q-ada-{tag}"
    target = f"mdt-q-dana-{tag}"

    async with live_conn() as conn, conn.transaction(), conn.cursor() as cur:
        await _seed_user(cur, admin, tier="admin")
        await _seed_user(cur, target, tier="internal")
        await _seed_home(cur, admin)
        dst_space = await _seed_space(cur, admin)
        src_space = await _seed_space(cur, target)
        await _seed_text_file(cur, dst_space, admin, "big.md", b"x" * 1024)
        moved_id, _ = await _seed_text_file(cur, src_space, target, "in.md", b"y" * 512)

    # Confirm target is already past a tiny quota and a normal write would fail.
    tiny = Limits(
        max_space_bytes=100,
        max_entries=100,
        max_trash_bytes=100,
        max_file_bytes=10_000,
        max_request_bytes=10_000,
        allowance_bytes=100,
    )
    with pytest.raises(DriveError) as exc:
        async with writes.locked(dst_space, tiny) as tx:
            ref = writes.ContentRef(_sha(b"new"), 3, True, "text/plain")
            await tx.save("new.md", ref, Actor(kind="person", user_id=admin, via="app"), data=b"new")
    assert exc.value.code == "over_quota"

    async with live_conn() as conn, conn.transaction():
        summary = await drive_transfer.transfer_member_drive(
            conn,
            target_user_id=target,
            actor_user_id=admin,
            member_label="Dana",
        )
    assert summary.moved_files == 1
    assert summary.target_space_id == dst_space
    assert await reads.live_entry(dst_space, entry_id=moved_id) is not None


async def test_concurrent_save_either_migrates_or_fails_explicitly(live_conn: Any) -> None:
    tag = uuid.uuid4().hex[:8]
    admin = f"mdt-c-ada-{tag}"
    target = f"mdt-c-dana-{tag}"

    async with live_conn() as conn, conn.transaction(), conn.cursor() as cur:
        await _seed_user(cur, admin, tier="admin")
        await _seed_user(cur, target, tier="internal")
        await _seed_home(cur, admin)
        dst_space = await _seed_space(cur, admin)
        src_space = await _seed_space(cur, target)
        await _seed_text_file(cur, src_space, target, "base.md", b"base")

    limits = Limits(
        max_space_bytes=None,
        max_entries=1000,
        max_trash_bytes=None,
        max_file_bytes=100_000,
        max_request_bytes=100_000,
        allowance_bytes=None,
    )
    save_error: DriveError | None = None

    async def _save() -> None:
        nonlocal save_error
        try:
            async with writes.locked(src_space, limits) as tx:
                ref = writes.ContentRef(_sha(b"concurrent"), 10, True, "text/plain")
                await tx.save(
                    "race.md",
                    ref,
                    Actor(kind="person", user_id=target, via="app"),
                    data=b"concurrent",
                )
        except DriveError as exc:
            save_error = exc

    async def _transfer() -> drive_transfer.DriveTransferSummary:
        async with live_conn() as conn, conn.transaction():
            return await drive_transfer.transfer_member_drive(
                conn,
                target_user_id=target,
                actor_user_id=admin,
                member_label="Dana",
            )

    _, summary = await asyncio.gather(_save(), _transfer())
    assert summary.target_space_id == dst_space
    assert await _fetch(live_conn, "SELECT 1 FROM drive_spaces WHERE space_id = %s::uuid", (src_space,)) == []
    migrated = await reads.live_entry(dst_space, path="来自 Dana/race.md")
    if save_error is None:
        assert migrated is not None
        assert summary.moved_files == 2
    else:
        assert save_error.code == "not_found"
        assert migrated is None
        assert summary.moved_files == 1


async def test_retire_source_user_resuming_transfers_drive_and_announces(
    live_conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tag = uuid.uuid4().hex[:8]
    admin = f"mdt-r-ada-{tag}"
    target = f"mdt-r-dana-{tag}"
    removal_id = str(uuid.uuid4())
    announced: list[str] = []

    async def _announce(space_id: str) -> None:
        announced.append(space_id)

    monkeypatch.setattr(
        transfer_mod.drive_feed,
        "announce",
        create_autospec(transfer_mod.drive_feed.announce, side_effect=_announce),
    )
    monkeypatch.setattr(
        transfer_mod,
        "is_supabase_admin_mode",
        create_autospec(transfer_mod.is_supabase_admin_mode, return_value=False),
    )

    async with live_conn() as conn, conn.transaction(), conn.cursor() as cur:
        await _seed_user(cur, admin, tier="admin")
        await _seed_user(cur, target, tier="internal")
        await _seed_home(cur, admin)
        dst_space = await _seed_space(cur, admin)
        src_space = await _seed_space(cur, target)
        moved_id, _ = await _seed_text_file(cur, src_space, target, "resume.md", b"resumed")
        await cur.execute(
            """
            INSERT INTO dalton_member_removals (
                removal_id, target_user_id, actor_user_id, mode, phase, step,
                previous_tier, email_snapshot, name_snapshot, attempt_gen,
                lease_expires_at, summary_json
            )
            VALUES (%s::uuid, %s, %s, 'transfer_to_admin', 'transferring',
                    'retire_source_user', 'internal', %s, 'Dana', 1,
                    clock_timestamp() + interval '60 seconds', %s::jsonb)
            """,
            (
                removal_id,
                target,
                admin,
                f"{target}@example.com",
                Jsonb(
                    {
                        "content_plan": {
                            "user_id": target,
                            "transfer": True,
                            "keep_workspace_ids": [],
                            "delete_workspace_ids": [],
                            "delete_thread_ids": [],
                            "drive_space_ids": [],
                            "computer_ids": [],
                            "automation_ids": [],
                            "store_prefixes": [],
                            "candidates": [],
                        }
                    }
                ),
            ),
        )

    (row,) = await _fetch(
        live_conn,
        "SELECT removal_id::text AS removal_id, attempt_gen, target_user_id,"
        " actor_user_id, name_snapshot, email_snapshot, step, summary_json,"
        " automation_snapshot FROM dalton_member_removals WHERE removal_id = %s::uuid",
        (removal_id,),
    )
    updated = await transfer_mod._step_retire_source_user(row, lease_seconds=60)
    assert (updated["phase"], updated["step"]) == ("completed", "done")
    assert updated["summary_json"]["retire_source_user"]["drive_spaces"] == {
        "moved_files": 1,
        "aborted_uploads": 0,
        "target_space_id": dst_space,
    }
    assert announced == [dst_space]
    assert await _fetch(live_conn, "SELECT 1 FROM users WHERE user_id = %s", (target,)) == []
    assert await reads.live_entry(dst_space, entry_id=moved_id) is not None


async def test_keep_updated_link_drive_seq_translated_across_spaces(live_conn: Any) -> None:
    tag = uuid.uuid4().hex[:8]
    admin = f"mdt-s-ada-{tag}"
    target = f"mdt-s-dana-{tag}"

    async with live_conn() as conn, conn.transaction(), conn.cursor() as cur:
        await _seed_user(cur, admin, tier="admin")
        await _seed_user(cur, target, tier="internal")
        await _seed_home(cur, admin)
        dst_space = await _seed_space(cur, admin)
        src_space = await _seed_space(cur, target)
        # Source sequence is far ahead of destination sequence.
        await cur.execute(
            "UPDATE drive_spaces SET change_seq = 500 WHERE space_id = %s::uuid", (src_space,)
        )
        await cur.execute(
            "UPDATE drive_spaces SET change_seq = 10 WHERE space_id = %s::uuid", (dst_space,)
        )
        caught_id, caught_sha = await _seed_text_file(cur, src_space, target, "caught.md", b"ok")
        behind_id, behind_sha = await _seed_text_file(cur, src_space, target, "behind.md", b"old")

        links: list[tuple[str, str, str, str, int]] = []
        for name, entry_id, sha, drive_seq in (
            ("caught.md", caught_id, caught_sha, 501),
            ("behind.md", behind_id, behind_sha, 400),
        ):
            artifact_id = str(uuid.uuid4())
            await cur.execute(
                "INSERT INTO share_links (code, workspace_id, artifact_id, kind, path,"
                " drive_entry_id, audience, files, keep_updated, shared_at, shared_seq, latest_seq)"
                " VALUES (%s, NULL, %s::uuid, 'drive_link', %s, %s::uuid, 'organization',"
                " ARRAY['.'], TRUE, now(), 1, 1)",
                (f"k{uuid.uuid4().hex[:11]}", artifact_id, entry_id, entry_id),
            )
            await cur.execute(
                "INSERT INTO artifact_versions (artifact_id, seq, entry_path, origin, byte_len)"
                " VALUES (%s::uuid, 1, %s, 'owner', 3)",
                (artifact_id, name),
            )
            await cur.execute(
                "INSERT INTO artifact_version_files (artifact_id, seq, path, user_id, sha256,"
                " byte_len, content_type, drive_entry_id, drive_seq)"
                " VALUES (%s::uuid, 1, %s, %s, %s, 3, 'text/markdown', %s::uuid, %s)",
                (artifact_id, name, target, sha, entry_id, drive_seq),
            )
            links.append((name, artifact_id, entry_id, sha, drive_seq))

    async with live_conn() as conn, conn.transaction():
        summary = await drive_transfer.transfer_member_drive(
            conn, target_user_id=target, actor_user_id=admin, member_label="Dana"
        )
    assert summary.moved_files == 2
    dst_seq = await reads.cursor(dst_space)
    assert dst_seq < 500

    (_, caught_art, caught_eid, _, _), (_, behind_art, _, _, _) = links
    rows = {
        r["artifact_id"]: r
        for r in await _fetch(
            live_conn,
            f"SELECT l.artifact_id::text AS artifact_id, f.drive_seq, {BEHIND} AS behind"
            " FROM share_links l"
            " JOIN artifact_version_files f ON f.artifact_id = l.artifact_id AND f.seq = 1"
            " WHERE l.artifact_id = ANY(%s::uuid[])",
            ([caught_art, behind_art],),
        )
    }
    assert rows[behind_art]["drive_seq"] == 0 and rows[behind_art]["behind"] is True
    assert rows[caught_art]["drive_seq"] == dst_seq and rows[caught_art]["behind"] is False

    # Editing the caught-up file in target space flips BEHIND to True.
    async with live_conn() as conn, conn.transaction():
        await conn.execute(
            "UPDATE drive_spaces SET change_seq = change_seq + 1 WHERE space_id = %s::uuid"
            " RETURNING change_seq",
            (dst_space,),
        )
        await conn.execute(
            "UPDATE drive_entries SET changed_seq = (SELECT change_seq FROM drive_spaces"
            " WHERE space_id = %s::uuid) WHERE entry_id = %s::uuid",
            (dst_space, caught_eid),
        )
    (after,) = await _fetch(
        live_conn,
        f"SELECT {BEHIND} AS behind FROM share_links l WHERE l.artifact_id = %s::uuid",
        (caught_art,),
    )
    assert after["behind"] is True


async def test_binary_blob_survives_transfer_and_user_delete(live_conn: Any) -> None:
    tag = uuid.uuid4().hex[:8]
    admin = f"mdt-b-ada-{tag}"
    target = f"mdt-b-dana-{tag}"
    payload = b"\x89PNG\r\n\x1a\n" + b"binary-body"
    digest = _sha(payload)

    async with live_conn() as conn, conn.transaction(), conn.cursor() as cur:
        await _seed_user(cur, admin, tier="admin")
        await _seed_user(cur, target, tier="internal")
        await _seed_home(cur, admin)
        dst_space = await _seed_space(cur, admin)
        src_space = await _seed_space(cur, target)
        await cur.execute(
            "INSERT INTO workspace_file_blobs (user_id, sha256, byte_len, condemned_at)"
            " VALUES (%s, %s, %s, NULL)",
            (target, digest, len(payload)),
        )
        entry_id = str(uuid.uuid4())
        await cur.execute(
            "INSERT INTO drive_entries (entry_id, space_id, path, path_key, parent, name,"
            " kind, head_seq, changed_seq)"
            " VALUES (%s::uuid, %s::uuid, 'deck.pdf', 'deck.pdf', '', 'deck.pdf', 'file', 1, 1)",
            (entry_id, src_space),
        )
        await cur.execute(
            "INSERT INTO drive_contents (space_id, sha256, byte_len, is_text, blob_user_id)"
            " VALUES (%s::uuid, %s, %s, FALSE, %s)",
            (src_space, digest, len(payload), target),
        )
        await cur.execute(
            "INSERT INTO drive_versions (entry_id, space_id, seq, sha256, byte_len,"
            " content_type, is_text, actor_kind, actor_user_id, via)"
            " VALUES (%s::uuid, %s::uuid, 1, %s, %s, 'application/pdf', FALSE, 'person', %s, 'app')",
            (entry_id, src_space, digest, len(payload), target),
        )

    async with live_conn() as conn, conn.transaction():
        summary = await drive_transfer.transfer_member_drive(
            conn, target_user_id=target, actor_user_id=admin, member_label="Dana"
        )
        await conn.execute("DELETE FROM users WHERE user_id = %s", (target,))
    assert summary.moved_files == 1

    # Blob registry row stays protected by KEEP_DRIVE_BLOBS and REFERENCED_SQL.
    async with live_conn() as conn, conn.transaction(), conn.cursor() as cur:
        await cur.execute(
            "UPDATE workspace_file_blobs SET condemned_at = NOW() WHERE user_id = %s AND sha256 = %s",
            (target, digest),
        )
        await cur.execute(
            "DELETE FROM workspace_file_blobs WHERE user_id = %s AND sha256 = %s",
            (target, digest),
        )
    (blob,) = await _fetch(
        live_conn,
        f"SELECT condemned_at, {REFERENCED_SQL} AS referenced"
        " FROM workspace_file_blobs b WHERE b.user_id = %s AND b.sha256 = %s",
        (target, digest),
    )
    assert blob["condemned_at"] is None and blob["referenced"] is True
    content = await reads.content_of(dst_space, entry_id, 1)
    assert content is not None and content.blob_user_id == target


async def test_long_extension_collision_falls_back_to_entry_id(live_conn: Any) -> None:
    tag = uuid.uuid4().hex[:8]
    admin = f"mdt-l-ada-{tag}"
    target = f"mdt-l-dana-{tag}"
    long_name = "a." + ("e" * 253)  # 255 bytes: beside() cannot fit " (2)." suffix
    deep_path = "/".join([*[f"d{i}" for i in range(MAX_DEPTH - 1)], long_name])

    async with live_conn() as conn, conn.transaction(), conn.cursor() as cur:
        await _seed_user(cur, admin, tier="admin")
        await _seed_user(cur, target, tier="internal")
        await _seed_home(cur, admin)
        dst_space = await _seed_space(cur, admin)
        src_space = await _seed_space(cur, target)
        top_id, _ = await _seed_text_file(cur, src_space, target, long_name, b"top")
        deep_id, _ = await _seed_text_file(cur, src_space, target, deep_path, b"deep")

    async with live_conn() as conn, conn.transaction():
        summary = await drive_transfer.transfer_member_drive(
            conn, target_user_id=target, actor_user_id=admin, member_label="Dana"
        )
    assert summary.moved_files == 2
    assert (await reads.live_entry(dst_space, entry_id=top_id)).path == f"来自 Dana/{long_name}"
    assert (await reads.live_entry(dst_space, entry_id=deep_id)).path == f"来自 Dana/{deep_id}"


async def test_resuming_from_transfer_store_completes_drive_handover(
    live_conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tag = uuid.uuid4().hex[:8]
    admin = f"mdt-ts-ada-{tag}"
    target = f"mdt-ts-dana-{tag}"
    removal_id = str(uuid.uuid4())
    announced: list[str] = []

    async def _announce(space_id: str) -> None:
        announced.append(space_id)

    monkeypatch.setattr(
        transfer_mod.drive_feed,
        "announce",
        create_autospec(transfer_mod.drive_feed.announce, side_effect=_announce),
    )
    monkeypatch.setattr(
        transfer_mod,
        "is_supabase_admin_mode",
        create_autospec(transfer_mod.is_supabase_admin_mode, return_value=False),
    )
    monkeypatch.setattr(
        transfer_mod,
        "invalidate_member_removal_cache",
        create_autospec(transfer_mod.invalidate_member_removal_cache),
    )
    monkeypatch.setattr(
        transfer_mod,
        "publish_member_removal_changed",
        create_autospec(transfer_mod.publish_member_removal_changed),
    )

    async with live_conn() as conn, conn.transaction(), conn.cursor() as cur:
        await _seed_user(cur, admin, tier="admin")
        await _seed_user(cur, target, tier="internal")
        await _seed_home(cur, admin)
        dst_space = await _seed_space(cur, admin)
        src_space = await _seed_space(cur, target)
        moved_id, _ = await _seed_text_file(cur, src_space, target, "from-store.md", b"ok")
        await cur.execute(
            """
            INSERT INTO dalton_member_removals (
                removal_id, target_user_id, actor_user_id, mode, phase, step,
                previous_tier, email_snapshot, name_snapshot, attempt_gen,
                lease_expires_at, summary_json
            )
            VALUES (%s::uuid, %s, %s, 'transfer_to_admin', 'transferring',
                    'transfer_store', 'internal', %s, 'Dana', 1,
                    clock_timestamp() + interval '60 seconds', '{}'::jsonb)
            """,
            (removal_id, target, admin, f"{target}@example.com"),
        )

    (row,) = await _fetch(
        live_conn,
        "SELECT removal_id::text AS removal_id, target_user_id, actor_user_id, mode, phase,"
        " step, attempt_gen, attempt_count, lease_expires_at, runtime_stopped,"
        " name_snapshot, email_snapshot, summary_json, automation_snapshot"
        " FROM dalton_member_removals WHERE removal_id = %s::uuid",
        (removal_id,),
    )
    assert await transfer_mod.run_member_transfer_row(row) == "processed"
    assert announced == [dst_space]
    assert await _fetch(live_conn, "SELECT 1 FROM users WHERE user_id = %s", (target,)) == []
    assert await reads.live_entry(dst_space, entry_id=moved_id) is not None


async def test_trash_30d_purge_cascades_drive_link(live_conn: Any) -> None:
    tag = uuid.uuid4().hex[:8]
    target = f"mdt-p-dana-{tag}"
    link_code = f"p{uuid.uuid4().hex[:11]}"

    async with live_conn() as conn, conn.transaction(), conn.cursor() as cur:
        await _seed_user(cur, target, tier="internal")
        src_space = await _seed_space(cur, target)
        entry_id, _ = await _seed_text_file(cur, src_space, target, "shared.md", b"pub")
        await cur.execute(
            "INSERT INTO share_links (code, workspace_id, kind, path, drive_entry_id,"
            " audience, files, shared_at, shared_seq, latest_seq)"
            " VALUES (%s, NULL, 'drive_link', %s, %s::uuid, 'organization', ARRAY['.'],"
            " now(), 1, 1)",
            (link_code, entry_id, entry_id),
        )

    async with live_conn() as conn, conn.transaction():
        stats = await purge_sql.execute_purge_content_in_tx(
            conn,
            target_user_id=target,
            workspace_ids=[],
            thread_ids=[],
            drive_space_ids=[src_space],
            automation_ids=[],
        )
    assert stats["drive_spaces"] == 1
    assert await _fetch(live_conn, "SELECT 1 FROM share_links WHERE code = %s", (link_code,)) == []
    assert await _fetch(live_conn, "SELECT 1 FROM drive_entries WHERE entry_id = %s::uuid", (entry_id,)) == []
