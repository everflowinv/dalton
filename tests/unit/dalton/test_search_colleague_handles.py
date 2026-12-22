"""Tests for colleague-workspace handle prefix hits in ``/api/v1/search``."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import create_autospec

import psycopg
import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from src.dalton import sharing as dalton_sharing
from src.dalton.database import thread_handles as dalton_handles
from src.server.dependencies.principal import Principal, get_principal
from src.server.models.search import SearchCursors, SearchResponse, ThreadHit
from src.server.services.search import query as search_service
from src.server.services.search.text import decode_cursor


def _make_hit(
    thread_id: str,
    handle: str,
    updated_at: datetime,
    *,
    title: str = "Own thread",
    workspace_id: str = "11111111-1111-4111-8111-111111111111",
    workspace_name: str = "Own WS",
) -> ThreadHit:
    return ThreadHit(
        thread_id=thread_id,
        title=title,
        workspace_id=workspace_id,
        workspace_name=workspace_name,
        updated_at=updated_at,
        is_pinned=False,
        has_title=True,
        match=[],
        handle=handle,
    )


def _make_row(
    thread_id: str,
    handle: str,
    updated_at: datetime,
    *,
    ws_owner: str = "u-bob",
    workspace_id: str = "22222222-2222-4222-8222-222222222222",
    workspace_name: str = "Bob WS",
    title: str = "Dispatched NVDA Q3",
) -> dict[str, Any]:
    return {
        "thread_id": thread_id,
        "workspace_id": workspace_id,
        "workspace_name": workspace_name,
        "title": title,
        "automation_name": None,
        "updated_at": updated_at,
        "is_pinned": False,
        "has_title": True,
        "handle": handle,
        "bot_id": None,
        "bot_role": None,
        "live": True,
        "_ws_owner": ws_owner,
    }


def _empty_response(
    threads: list[ThreadHit] | None = None,
    next_threads: str | None = None,
    failed: list[str] | None = None,
) -> SearchResponse:
    return SearchResponse(
        threads=threads or [],
        turns=[],
        files=[],
        next_cursor=SearchCursors(threads=next_threads, turns=None, files=None),
        failed=failed or [],
    )


def _autospec_db_pool(
    rows: list[dict[str, Any]],
    captured: list[tuple[str, dict[str, Any]]],
):
    """Build an autospecced psycopg async pool honoring keyset ``after`` and ``LIMIT``."""
    from src.server.database import pool

    db_conn = create_autospec(psycopg.AsyncConnection, instance=True)
    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    last_batch: list[dict[str, Any]] = []

    async def _execute(
        query: Any,
        params: dict[str, Any] | None = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> Any:
        sql = str(query)
        p = dict(params or {})
        captured.append((sql, p))
        if "SET LOCAL statement_timeout" in sql:
            return cur
        filtered = list(rows)
        if "after0" in p and "after1" in p and "after2" in p:
            after_key = (bool(p["after0"]), p["after1"], p["after2"])
            filtered = [
                r
                for r in filtered
                if (bool(r.get("live", True)), r["updated_at"], r["thread_id"]) < after_key
            ]
        elif "after0" in p and "after1" in p:
            after_key = (p["after0"], p["after1"])
            filtered = [
                r for r in filtered if (r["updated_at"], r["thread_id"]) < after_key
            ]
        filtered.sort(
            key=lambda r: (bool(r.get("live", True)), r["updated_at"], r["thread_id"]),
            reverse=True,
        )
        fetch_limit = int(p.get("fetch_limit", len(filtered)))
        last_batch.clear()
        last_batch.extend(filtered[:fetch_limit])
        return cur

    async def _fetchall() -> list[dict[str, Any]]:
        return list(last_batch)

    cur.execute.side_effect = _execute
    cur.fetchall.side_effect = _fetchall
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False

    @asynccontextmanager
    async def _transaction(
        savepoint_name: str | None = None, force_rollback: bool = False
    ):
        yield None

    db_conn.transaction.side_effect = _transaction
    db_conn.cursor.return_value = cur

    @asynccontextmanager
    async def _get_db_connection(conn: Any = None):
        yield db_conn

    return create_autospec(pool.get_db_connection, side_effect=_get_db_connection)


@pytest.mark.asyncio
async def test_search_includes_visible_colleague_thread_and_hides_invisible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t_visible = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    t_hidden = datetime(2026, 12, 21, 11, 0, tzinfo=timezone.utc)
    t_own = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)

    tid_visible = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1"
    tid_hidden = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2"
    tid_own = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb1"

    rows = [
        _make_row(tid_hidden, "nvda-secret", t_hidden, title="Hidden thread"),
        _make_row(tid_visible, "nvda-colleague", t_visible, title="Visible dispatched"),
    ]
    captured: list[tuple[str, dict[str, Any]]] = []

    from src.server.database import pool

    monkeypatch.setattr(pool, "get_db_connection", _autospec_db_pool(rows, captured))
    monkeypatch.setattr(
        dalton_sharing,
        "_sharing_auth_enabled",
        create_autospec(dalton_sharing._sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, return_value="internal"),
    )

    async def _require_access(thread_id: str, user_id: str, *, channel: str, need: str, conn: Any = None) -> str:
        assert user_id == "u-alice"
        assert channel == "web"
        assert need == "read"
        if thread_id == tid_visible:
            return "u-alice"
        raise HTTPException(status_code=403, detail="Forbidden")

    monkeypatch.setattr(
        dalton_sharing,
        "require_thread_access",
        create_autospec(dalton_sharing.require_thread_access, side_effect=_require_access),
    )

    base_resp = _empty_response(
        threads=[_make_hit(tid_own, "nvda-own", t_own)]
    )
    merged = await dalton_handles.merge_colleague_handle_hits(
        "u-alice",
        "nvda-",
        base_resp,
        kinds=["threads"],
        limit=8,
    )

    # Visible colleague hit merged ahead of older own hit; hidden hit excluded.
    assert [h.thread_id for h in merged.threads] == [tid_visible, tid_own]
    assert merged.threads[0].handle == "nvda-colleague"
    # SQL reuses colleague personal-workspace predicate + handle prefix match.
    query_sql, query_params = captured[-1]
    assert "shared_workspaces" in query_sql
    assert "thread_handles" in query_sql
    assert "w.status <> 'deleted' OR t.user_id = %(user_id)s" in query_sql
    assert query_params["handle_start"] == "nvda-"
    assert query_params["handle_like"] == "nvda-%"


@pytest.mark.asyncio
async def test_search_external_member_never_queries_colleague_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        dalton_sharing,
        "_sharing_auth_enabled",
        create_autospec(dalton_sharing._sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, return_value="external"),
    )
    query_spy = create_autospec(dalton_handles._query_colleague_handle_candidates)
    monkeypatch.setattr(dalton_handles, "_query_colleague_handle_candidates", query_spy)

    own_hit = _make_hit(
        "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb1",
        "nvda-own",
        datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc),
    )
    base_resp = _empty_response(threads=[own_hit])
    merged = await dalton_handles.merge_colleague_handle_hits(
        "u-external",
        "nvda-",
        base_resp,
        kinds=["threads"],
        limit=8,
    )

    assert merged is base_resp
    query_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_merges_and_repaginates_when_colleague_hit_exceeds_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t1 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 12, 21, 11, 0, tzinfo=timezone.utc)
    tid1 = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb1"
    tid2 = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb2"
    tid3 = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa3"

    monkeypatch.setattr(
        dalton_sharing,
        "_sharing_auth_enabled",
        create_autospec(dalton_sharing._sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        dalton_handles,
        "_query_colleague_handle_candidates",
        create_autospec(
            dalton_handles._query_colleague_handle_candidates,
            return_value=[_make_row(tid3, "nvda-col", t3)],
        ),
    )

    base_resp = _empty_response(
        threads=[
            _make_hit(tid1, "nvda-1", t1),
            _make_hit(tid2, "nvda-2", t2),
        ]
    )
    merged = await dalton_handles.merge_colleague_handle_hits(
        "u-alice",
        "nvda-",
        base_resp,
        kinds=["threads"],
        limit=2,
    )

    assert [h.thread_id for h in merged.threads] == [tid3, tid1]
    assert merged.next_cursor.threads is not None
    cur = decode_cursor(merged.next_cursor.threads)
    assert cur.kind == "threads"
    assert cur.key[2] == tid1


@pytest.mark.asyncio
async def test_api_search_endpoint_wires_colleague_handle_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.server.app import search as search_router
    from src.utils.cache import throttle as throttle_mod

    app = FastAPI()
    app.include_router(search_router.router)
    principal = Principal("u-alice", "session")
    app.dependency_overrides[get_principal] = lambda: principal

    monkeypatch.setattr(
        throttle_mod,
        "throttle",
        create_autospec(throttle_mod.throttle, return_value=True),
    )
    monkeypatch.setattr(
        search_router,
        "throttle",
        create_autospec(search_router.throttle, return_value=True),
    )
    monkeypatch.setattr(
        search_router,
        "_reached",
        create_autospec(search_router._reached, return_value=[]),
    )
    monkeypatch.setattr(
        search_service,
        "search",
        create_autospec(search_service.search, return_value=_empty_response()),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "_sharing_auth_enabled",
        create_autospec(dalton_sharing._sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, return_value="internal"),
    )

    tid_col = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa9"
    t_col = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        dalton_handles,
        "_query_colleague_handle_candidates",
        create_autospec(
            dalton_handles._query_colleague_handle_candidates,
            return_value=[_make_row(tid_col, "nvda-memo", t_col)],
        ),
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res = await client.get("/api/v1/search", params={"q": "nvda-", "kinds": "threads"})

    assert res.status_code == 200
    body = res.json()
    assert [t["thread_id"] for t in body["threads"]] == [tid_col]
    assert body["threads"][0]["handle"] == "nvda-memo"


@pytest.mark.asyncio
async def test_search_pages_past_20_unreadable_colleague_hits_without_skipping_readable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_time = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    unreadable_rows = [
        _make_row(
            f"aaaaaaaa-aaaa-4aaa-8aaa-{i:012d}",
            f"nvda-hidden-{i:02d}",
            base_time - timedelta(minutes=i),
            title=f"Hidden {i}",
        )
        for i in range(1, 21)
    ]
    tid_readable = "aaaaaaaa-aaaa-4aaa-8aaa-000000000021"
    readable_row = _make_row(
        tid_readable,
        "nvda-readable-21",
        base_time - timedelta(minutes=21),
        title="Readable 21",
    )
    tid_own = "bbbbbbbb-bbbb-4bbb-8bbb-000000000099"
    own_hit = _make_hit(
        tid_own,
        "nvda-own",
        base_time - timedelta(minutes=30),
        title="Older own thread",
    )
    captured: list[tuple[str, dict[str, Any]]] = []

    from src.server.database import pool

    monkeypatch.setattr(
        pool,
        "get_db_connection",
        _autospec_db_pool([*unreadable_rows, readable_row], captured),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "_sharing_auth_enabled",
        create_autospec(dalton_sharing._sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, return_value="internal"),
    )

    async def _require_access(
        thread_id: str,
        user_id: str,
        *,
        channel: str,
        need: str,
        conn: Any = None,
    ) -> str:
        if thread_id == tid_readable:
            return user_id
        raise HTTPException(status_code=403, detail="Forbidden")

    monkeypatch.setattr(
        dalton_sharing,
        "require_thread_access",
        create_autospec(dalton_sharing.require_thread_access, side_effect=_require_access),
    )

    # Page 1: upstream returns the older own hit; colleague leg must walk past 20 denied rows to find #21.
    page1 = await dalton_handles.merge_colleague_handle_hits(
        "u-alice",
        "nvda-",
        _empty_response(threads=[own_hit]),
        kinds=["threads"],
        limit=1,
    )
    assert [h.thread_id for h in page1.threads] == [tid_readable]
    assert page1.next_cursor.threads is not None

    # Verify colleague query actually ran more than one keyset batch.
    select_calls = [sql for sql, _ in captured if "SELECT t.conversation_thread_id" in sql]
    assert len(select_calls) == 2

    # Page 2: with cursor from page 1, returns the older own hit and no further cursor.
    page2 = await dalton_handles.merge_colleague_handle_hits(
        "u-alice",
        "nvda-",
        _empty_response(threads=[own_hit]),
        kinds=["threads"],
        limit=1,
        cursor=page1.next_cursor.threads,
    )
    assert [h.thread_id for h in page2.threads] == [tid_own]
    assert page2.next_cursor.threads is None


@pytest.mark.asyncio
async def test_search_skips_colleague_merge_when_upstream_threads_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    query_spy = create_autospec(dalton_handles._query_colleague_handle_candidates)
    monkeypatch.setattr(dalton_handles, "_query_colleague_handle_candidates", query_spy)
    failed_resp = _empty_response(failed=["threads"])

    result = await dalton_handles.merge_colleague_handle_hits(
        "u-alice",
        "nvda-",
        failed_resp,
        kinds=["threads"],
        limit=8,
    )
    assert result is failed_resp
    query_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_clears_corrected_when_raw_query_hits_colleague_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t_col = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
    t_corr = datetime(2026, 12, 22, 11, 0, tzinfo=timezone.utc)
    tid_col = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaa10"
    tid_corr = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbb10"

    monkeypatch.setattr(
        dalton_sharing,
        "_sharing_auth_enabled",
        create_autospec(dalton_sharing._sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, return_value="internal"),
    )

    corrected_resp = SearchResponse(
        threads=[_make_hit(tid_corr, "nvda-fixed", t_corr, title="Corrected hit")],
        turns=[],
        files=[],
        next_cursor=SearchCursors(threads="cursor-from-corrected", turns=None, files=None),
        failed=[],
        corrected="nvda-fixed",
    )

    # Case 1: raw query matches a colleague handle -> return raw colleague hit and clear `corrected`.
    candidate_mock = create_autospec(
        dalton_handles._query_colleague_handle_candidates,
        return_value=[_make_row(tid_col, "nvda-raw", t_col, title="Raw colleague")],
    )
    monkeypatch.setattr(dalton_handles, "_query_colleague_handle_candidates", candidate_mock)
    hit_result = await dalton_handles.merge_colleague_handle_hits(
        "u-alice",
        "nvda-raw",
        corrected_resp,
        kinds=["threads"],
        limit=8,
    )
    assert hit_result.corrected is None
    assert [h.thread_id for h in hit_result.threads] == [tid_col]
    assert hit_result.turns == []
    assert hit_result.files == []
    assert hit_result.next_cursor.threads is None

    # Case 2: raw query matches no colleague handle -> return upstream response unchanged.
    candidate_mock.return_value = []
    miss_result = await dalton_handles.merge_colleague_handle_hits(
        "u-alice",
        "nvda-miss",
        corrected_resp,
        kinds=["threads"],
        limit=8,
    )
    assert miss_result is corrected_resp
    assert miss_result.corrected == "nvda-fixed"
