"""Tests for sync34 search purge coverage and personal-integration visibility."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any
from unittest.mock import create_autospec

import psycopg
import pytest

from src.dalton.database.thread_handles import personal_visibility_sql
from src.dalton.services import purge_fence
from src.server.database.search import index as search_index_db
from src.server.database.search import read as search_read_db
from src.server.database.search import tasks as search_tasks_db
from src.server.database.search import vocabulary as search_vocab_db
from src.server.database.search.scope import Scope, listed_sql, said_in_sql, said_sql
from src.server.services.history.committed import CommittedTexts, SentDuring
from src.server.services.search import tasks as search_tasks_svc


def _autospec_fenced_pool(
    *,
    in_progress: bool,
    current_gen: int,
    executed_sqls: list[str],
):
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    cur = create_autospec(psycopg.AsyncCursor, instance=True)

    async def _execute(
        query: Any,
        params: Any = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> Any:
        sql = str(query)
        executed_sqls.append(sql)
        if "FOR SHARE" in sql:
            cur.fetchone.return_value = {
                "personal_purge_in_progress": in_progress,
                "personal_purge_generation": current_gen,
            }
        return cur

    cur.execute.side_effect = _execute
    cur.rowcount = 1
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False

    @asynccontextmanager
    async def _tx(savepoint_name: str | None = None, force_rollback: bool = False):
        yield None

    conn.transaction.side_effect = _tx
    conn.cursor.return_value = cur

    @asynccontextmanager
    async def _get_conn(existing: Any = None):
        yield conn

    return _get_conn


def test_build_guarded_search_rows_clears_sent_during_for_purged_turns() -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
    purged_src = search_index_db.TurnSource(
        turn_index=2,
        response_id="resp-purged",
        user_text="old email query",
        query_type=None,
        turn_at=now,
    )
    live_src = search_index_db.TurnSource(
        turn_index=3,
        response_id="resp-live",
        user_text=(
            "public question\n\n<file-comments>\n<comment path=\"a.md\">\n"
            "<message>public comment</message>\n</comment>\n</file-comments>"
        ),
        query_type=None,
        turn_at=now,
        comments={"comments": []},
    )
    read = CommittedTexts(
        replies={"resp-purged": "secret reply", "resp-live": "public reply"},
        unread=frozenset(),
        sent={
            "resp-purged": (SentDuring("m1", "secret steer", "u-alice", now),),
            "resp-live": (SentDuring("m2", "public steer", "u-alice", now),),
        },
    )
    rows, gen = purge_fence.build_guarded_search_rows(
        [purged_src, live_src],
        read,
        purge_state=(False, 7, [[1, 2]]),
        clean_fn=lambda s: s or "",
    )
    assert gen == 7
    by_id = {r.response_id: r for r in rows}
    assert by_id["resp-purged"].user_text == ""
    assert by_id["resp-purged"].answer_text == ""
    assert list(by_id["resp-purged"].sent_during) == []
    assert by_id["resp-purged"].answer_read is True
    # A send of comments is found by the words the person wrote, not by its markup.
    assert by_id["resp-live"].user_text == "public question\n\npublic comment"
    assert [m.text for m in by_id["resp-live"].sent_during] == ["public steer"]


@pytest.mark.asyncio
async def test_index_tasks_skips_purged_turns_and_writes_empty_fenced_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
    tid = "11111111-1111-4111-8111-111111111111"
    purged_task = search_tasks_db.TaskSource(
        task_id="t-purged",
        task_run_id="22222222-2222-4222-8222-222222222222",
        checkpoint_id="cp-1",
        drew_nothing=False,
        turn_index=2,
    )
    monkeypatch.setattr(
        purge_fence,
        "read_thread_purge_state",
        create_autospec(
            purge_fence.read_thread_purge_state,
            return_value=(False, 9, [[2, 2]]),
        ),
    )
    monkeypatch.setattr(
        search_tasks_db,
        "tasks_to_index",
        create_autospec(search_tasks_db.tasks_to_index, return_value=([purged_task], now)),
    )
    write_spy = create_autospec(search_tasks_db.write_tasks, return_value=1)
    monkeypatch.setattr(search_tasks_db, "write_tasks", write_spy)

    from src.server.services.history.reader import CheckpointHistoryReader

    reader = create_autospec(CheckpointHistoryReader, instance=True)
    monkeypatch.setattr(
        CheckpointHistoryReader,
        "get_instance",
        classmethod(lambda cls: reader),
    )

    written = await search_tasks_svc.index_tasks(tid)
    assert written == 1
    reader.aget_task_history.assert_not_awaited()
    write_spy.assert_awaited_once_with(
        tid,
        [search_tasks_db.IndexedTask(purged_task.task_run_id, "")],
        read_at=now,
        expected_purge_gen=9,
    )


@pytest.mark.asyncio
async def test_concurrent_purge_drops_stale_turn_and_task_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.server.database import pool

    now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
    tid = "11111111-1111-4111-8111-111111111111"
    rid = "22222222-2222-4222-8222-222222222222"

    for in_progress, current_gen in ((True, 1), (False, 2)):
        turn_sqls: list[str] = []
        monkeypatch.setattr(
            pool,
            "get_db_connection",
            _autospec_fenced_pool(
                in_progress=in_progress,
                current_gen=current_gen,
                executed_sqls=turn_sqls,
            ),
        )
        wrote_turns = await search_index_db.write_turns(
            tid,
            [
                search_index_db.IndexedTurn(
                    response_id=rid,
                    user_text="old query",
                    answer_text="old answer",
                    answer_read=True,
                    turn_at=now,
                    sent_during=[search_index_db.SentMessage("m1", "old steer", "u-1", now)],
                )
            ],
            read_at=now,
            expected_purge_gen=1,
        )
        assert wrote_turns == 0
        assert any("FOR SHARE" in s for s in turn_sqls)
        assert not any("INSERT INTO thread_search_turns" in s for s in turn_sqls)

        task_sqls: list[str] = []
        monkeypatch.setattr(
            pool,
            "get_db_connection",
            _autospec_fenced_pool(
                in_progress=in_progress,
                current_gen=current_gen,
                executed_sqls=task_sqls,
            ),
        )
        wrote_tasks = await search_tasks_db.write_tasks(
            tid,
            [search_tasks_db.IndexedTask(rid, "old secret task report")],
            read_at=now,
            expected_purge_gen=1,
        )
        assert wrote_tasks == 0
        assert any("FOR SHARE" in s for s in task_sqls)
        assert not any("INSERT INTO thread_search_tasks" in s for s in task_sqls)


def test_purge_sql_clears_sent_during_and_task_reports() -> None:
    import pathlib

    src = pathlib.Path("src/dalton/services/integration_data_purge.py").read_text(
        encoding="utf-8"
    )
    assert "sent_during = '[]'::jsonb" in src
    assert "UPDATE thread_search_tasks" in src
    assert "SET report = ''" in src
    assert "turn_index BETWEEN %s AND %s" in src
    assert "UPDATE subagent_tasks" in src
    assert "SET description = ''" in src


@pytest.mark.asyncio
async def test_personal_email_thread_excluded_from_results_preview_and_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pred = personal_visibility_sql("t", "w.user_id", "%(user_id)s")
    parent_pred = personal_visibility_sql("parent", "w.user_id", "%(user_id)s")
    scope = Scope(
        user_id="u-colleague",
        shared=["33333333-3333-4333-8333-333333333333"],
        posts=True,
        tasks=True,
    )

    assert pred in listed_sql(scope)
    said_in_params: dict[str, Any] = {}
    said_in = said_in_sql(said_in_params, scope)
    assert f"AND {pred}" in said_in
    assert parent_pred in said_in

    # Group chat branch sits inside `({kinds})` before the outer `AND {pred}`.
    where_tail = said_in.split("WHERE ", 1)[1]
    assert where_tail.endswith(f"AND {pred}")

    # `said_sql` pulls turns (+ sent_during via CROSS JOIN LATERAL), thread_search_tasks, and group posts from `owned` CTE.
    said_params: dict[str, Any] = {}
    said = said_sql(said_params, scope)
    assert "thread_search_turns" in said
    assert "sent_during" in said
    assert "CROSS JOIN LATERAL" in said
    assert "thread_search_tasks" in said
    assert "thread_posts" in said
    assert said.count("FROM owned o") == 3

    # Preview (`get_turn_texts`) and spelling (`vocabulary.absent` / `vocabulary.words`) use `said_in_sql`.
    captured_sqls: list[str] = []

    async def _fake_fetch(row_cls: Any, sql: str, params: dict[str, Any], **kwargs: Any) -> list[Any]:
        captured_sqls.append(sql)
        if row_cls is search_vocab_db._Seen:
            return [search_vocab_db._Seen(seen=[False])]
        return []

    monkeypatch.setattr(search_vocab_db, "fetch", _fake_fetch)
    await search_vocab_db.absent(scope, ["secretmail"])
    await search_vocab_db.words(scope, shortest=3, longest=20)
    assert len(captured_sqls) == 2
    for sql in captured_sqls:
        assert f"AND {pred}" in sql
        assert parent_pred in sql

    preview_sqls: list[str] = []
    from src.server.database import pool

    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    cur = create_autospec(psycopg.AsyncCursor, instance=True)

    async def _exec(query: Any, params: Any = None, **kwargs: Any) -> Any:
        preview_sqls.append(str(query))
        return cur

    cur.execute.side_effect = _exec
    cur.fetchone.return_value = None
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False
    conn.cursor.return_value = cur

    @asynccontextmanager
    async def _get_conn(existing: Any = None):
        yield conn

    monkeypatch.setattr(pool, "get_db_connection", _get_conn)
    for source, item in (("turn", "m-steer"), ("task", "k-report"), ("post", "44444444-4444-4444-8444-444444444444")):
        preview = await search_read_db.get_turn_texts(
            scope, turn_index=1, clip=None, source=source, item=item
        )
        assert preview is None
    assert len(preview_sqls) == 3
    for sql in preview_sqls:
        assert f"AND {pred}" in sql
        assert parent_pred in sql
