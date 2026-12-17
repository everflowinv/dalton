"""Colleague personal-workspace thread handle visibility (sync22 seam 1).

Covers threads in colleagues' personal workspaces (``workspaces.user_id != caller``,
not in upstream ``shared_workspaces``) — both threads dispatched by the caller
and threads started by the colleague in a Dalton-shared workspace. ``db.visible()``
enables the colleague SQL branch only when ``colleague_handle_scope(shared=True)``
is active (default ``False``) and ``sharing._sharing_auth_enabled()`` is active,
bounds SQL candidates with ``LIMIT 20``, and verifies every non-own, non-shared
row through ``sharing.require_thread_access(..., channel="web", need="read")``
(skipping only 403/404 and propagating other errors such as 503).
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import create_autospec

import psycopg
import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from src.config import settings as app_settings
from src.dalton import capabilities as dalton_caps
from src.dalton import sharing as dalton_sharing
from src.dalton.database.thread_handles import (
    COLLEAGUE_CANDIDATE_LIMIT,
    colleague_handle_scope,
)
from src.server.database import thread_handles as handles_db
from src.server.database.conversation.thread_reach import personal_workspace_sql
from src.server.dependencies.principal import Principal, get_principal
from src.server.services import cli_tokens
from src.server.services import thread_handles as handles_svc
from src.server.services.shared_workspaces import feed as shared_feed
from tests.conftest import create_test_app

_WS_ALICE = "11111111-1111-4111-8111-111111111111"
_WS_BOB = "22222222-2222-4222-8222-222222222222"
_WS_BOB_DELETED = "33333333-3333-4333-8333-333333333333"
_WS_SHARED = "44444444-4444-4444-8444-444444444444"
_WS_DAVE = "55555555-5555-4555-8555-555555555555"

# Deliberately keep _TH_ALICE_OWN lexicographically LARGER than _TH_DAVE_DISPATCHED
# so the "own handle wins" test fails if ``ORDER BY own DESC`` is removed.
_TH_DAVE_DISPATCHED = "00000000-0000-4000-8000-000000000006"
_TH_TRIAGE_1 = "00000000-0000-4000-8000-000000007001"
_TH_TRIAGE_2 = "00000000-0000-4000-8000-000000007002"
_TH_TRIAGE_3 = "00000000-0000-4000-8000-000000007003"
_TH_AMBIG_1 = "00000000-0000-4000-8000-000000007011"
_TH_AMBIG_2 = "00000000-0000-4000-8000-000000007012"
_TH_AMBIG_3 = "00000000-0000-4000-8000-000000007013"
_TH_DISPATCHED = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1"
_TH_DELETED_WS = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2"
_TH_SHARED_PUB = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa4"
_TH_SHARED_PRIV = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa5"
_TH_SHARED_ALICE = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa7"
_TH_FOREIGN_OWN_HANDLE = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa8"
_TH_BOB_SHARED_WS = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa9"
_TH_ALICE_OWN = "ffffffff-ffff-4fff-8fff-ffffffffffff"

_ANY_SHARED_RE = re.compile(
    r"([a-zA-Z0-9_.]+)\s*=\s*ANY\(%\(shared\)s::uuid\[\]\)"
)
_NAMED_PARAM_RE = re.compile(r"%\(([a-zA-Z0-9_]+)\)s")

_ORIG_REQUIRE_THREAD_ACCESS = dalton_sharing.require_thread_access

# Default per-user readable foreign threads in Dalton personal workspaces:
# Alice can read her dispatched threads and Bob's Dalton-shared thread;
# Carol and Bob have no grant on each other's / Alice's private threads unless added.
_DEFAULT_ALLOWED_FOREIGN: dict[str, set[str]] = {
    "u-alice": {
        _TH_DISPATCHED,
        _TH_DAVE_DISPATCHED,
        _TH_BOB_SHARED_WS,
        _TH_TRIAGE_1,
        _TH_TRIAGE_2,
        _TH_AMBIG_1,
        _TH_FOREIGN_OWN_HANDLE,
    },
}


def _pg_to_sqlite(sql: str, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Translate ``db.visible``'s PostgreSQL SQL to SQLite while preserving
    every boolean operator, parenthesis, JOIN, NOT EXISTS, ORDER BY, and LIMIT
    verbatim."""
    bound = dict(params)
    shared = list(bound.pop("shared", None) or [])

    def _replace_any(match: re.Match[str]) -> str:
        col = match.group(1)
        if not shared:
            return "0"
        placeholders = []
        for idx, val in enumerate(shared):
            key = f"_shared_{idx}"
            bound[key] = val
            placeholders.append(f":{key}")
        return f"{col} IN ({', '.join(placeholders)})"

    translated = _ANY_SHARED_RE.sub(_replace_any, sql)
    translated = translated.replace("::text", "")
    translated = re.sub(
        r"(\w+)\.metadata->'fork'->>'(\w+)'",
        r"json_extract(\1.metadata, '$.fork.\2')",
        translated,
    )
    translated = translated.replace("IS DISTINCT FROM", "IS NOT")
    translated = _NAMED_PARAM_RE.sub(r":\1", translated)
    return translated, bound


def _make_sqlite_fixture() -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    # Enforce production PRIMARY KEY (user_id, handle) on thread_handles so
    # fixture data cannot violate the real schema constraint.
    con.executescript(
        """
        CREATE TABLE workspaces (
            workspace_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            status TEXT NOT NULL
        );
        CREATE TABLE shared_workspaces (
            workspace_id TEXT PRIMARY KEY
        );
        CREATE TABLE conversation_threads (
            conversation_thread_id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL,
            user_id TEXT,
            created_by TEXT,
            workspace_shared_at TEXT,
            title TEXT,
            metadata TEXT DEFAULT '{}'
        );
        CREATE TABLE conversation_queries (
            conversation_thread_id TEXT NOT NULL
        );
        CREATE TABLE thread_handles (
            user_id TEXT NOT NULL,
            handle TEXT NOT NULL,
            thread_id TEXT NOT NULL,
            is_current INTEGER NOT NULL DEFAULT 1,
            placeholder INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, handle)
        );
        """
    )
    con.executemany(
        "INSERT INTO workspaces (workspace_id, user_id, status) VALUES (?, ?, ?)",
        [
            (_WS_ALICE, "u-alice", "running"),
            (_WS_BOB, "u-bob", "running"),
            (_WS_BOB_DELETED, "u-bob", "deleted"),
            (_WS_SHARED, "shared-holder", "running"),
            (_WS_DAVE, "u-dave", "running"),
        ],
    )
    con.execute(
        "INSERT INTO shared_workspaces (workspace_id) VALUES (?)",
        (_WS_SHARED,),
    )
    # Insert Dave's dispatched thread BEFORE Alice's own thread so both
    # insertion order and UUID order put Dave first without ``ORDER BY own DESC``.
    con.executemany(
        """
        INSERT INTO conversation_threads
            (conversation_thread_id, workspace_id, user_id, created_by, workspace_shared_at, title)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            # Alice dispatched into Dave's workspace (smaller UUID, inserted first)
            (_TH_DAVE_DISPATCHED, _WS_DAVE, "u-alice", None, None, "Dave work"),
            # Three-candidate truncation scenario (triage-7001): 1 & 2 denied colleague, 3 readable shared
            (_TH_TRIAGE_1, _WS_BOB, "u-alice", None, None, "Denied 1"),
            (_TH_TRIAGE_2, _WS_DAVE, "u-alice", None, None, "Denied 2"),
            (_TH_TRIAGE_3, _WS_SHARED, "u-erin", "u-erin", "2026-12-14T00:00:00Z", "Readable 3"),
            # Three-candidate ambiguity scenario (ambig-7002): 1 denied colleague, 2 & 3 readable shared
            (_TH_AMBIG_1, _WS_BOB, "u-alice", None, None, "Denied A"),
            (_TH_AMBIG_2, _WS_SHARED, "u-erin", "u-erin", "2026-12-14T00:00:00Z", "Readable B"),
            (_TH_AMBIG_3, _WS_SHARED, "u-dave", "u-dave", "2026-12-14T00:00:00Z", "Readable C"),
            # Alice dispatched into Bob's live workspace: t.user_id='u-alice', created_by=NULL
            (_TH_DISPATCHED, _WS_BOB, "u-alice", None, None, "TSMC capex"),
            # Bob's own thread (t.user_id='u-bob') in Bob's Dalton-shared personal workspace
            (_TH_BOB_SHARED_WS, _WS_BOB, "u-bob", None, None, "Bob semi notes"),
            # Alice dispatched into Bob's soft-deleted workspace
            (_TH_DELETED_WS, _WS_BOB_DELETED, "u-alice", None, None, "Old note"),
            # Shared workspace: Bob's shared thread (production POST /threads sets both user_id & created_by)
            (_TH_SHARED_PUB, _WS_SHARED, "u-bob", "u-bob", "2026-12-14T00:00:00Z", "Shared pub"),
            # Shared workspace: Bob's private thread
            (_TH_SHARED_PRIV, _WS_SHARED, "u-bob", "u-bob", None, "Bob private"),
            # Shared workspace: Alice's thread (both user_id='u-alice' and created_by='u-alice')
            (_TH_SHARED_ALICE, _WS_SHARED, "u-alice", "u-alice", "2026-12-14T00:00:00Z", "Alice shared"),
            # Foreign workspace thread whose handle happens to be filed under caller (own=True)
            (_TH_FOREIGN_OWN_HANDLE, _WS_BOB, "u-alice", "u-alice", None, "Foreign own handle"),
            # Alice's own thread in Alice's workspace (largest UUID, inserted last)
            (_TH_ALICE_OWN, _WS_ALICE, None, None, None, "Alice own"),
        ],
    )
    con.executemany(
        """
        INSERT INTO thread_handles (user_id, handle, thread_id, is_current, placeholder)
        VALUES (?, ?, ?, ?, ?)
        """,
        [
            # Handle filed under Bob (workspace owner), with a superseded placeholder
            ("u-bob", "thread-4001", _TH_DISPATCHED, 0, 1),
            ("u-bob", "tsmc-capex-4001", _TH_DISPATCHED, 1, 0),
            # Bob's own thread in Bob's Dalton-shared personal workspace
            ("u-bob", "bob-notes-4008", _TH_BOB_SHARED_WS, 1, 0),
            # Deleted workspace thread handle
            ("u-bob", "old-note-4002", _TH_DELETED_WS, 1, 0),
            # Alice's own handle
            ("u-alice", "alice-own-4003", _TH_ALICE_OWN, 1, 0),
            # Shared workspace handles
            ("u-bob", "shared-pub-4004", _TH_SHARED_PUB, 1, 0),
            ("u-bob", "bob-priv-4005", _TH_SHARED_PRIV, 1, 0),
            ("u-alice", "shared-alice-4006", _TH_SHARED_ALICE, 1, 0),
            # Foreign workspace thread whose handle is filed under Alice (own=True)
            ("u-alice", "foreign-own-4007", _TH_FOREIGN_OWN_HANDLE, 1, 0),
            # Three-candidate truncation handle (3 distinct handle owners, all own=False for Alice)
            ("u-bob", "triage-7001", _TH_TRIAGE_1, 1, 0),
            ("u-dave", "triage-7001", _TH_TRIAGE_2, 1, 0),
            ("u-erin", "triage-7001", _TH_TRIAGE_3, 1, 0),
            # Three-candidate ambiguity handle (3 distinct handle owners, all own=False for Alice)
            ("u-bob", "ambig-7002", _TH_AMBIG_1, 1, 0),
            ("u-erin", "ambig-7002", _TH_AMBIG_2, 1, 0),
            ("u-dave", "ambig-7002", _TH_AMBIG_3, 1, 0),
            # Ambiguous handle across two colleague-dispatched threads (Bob & Dave)
            ("u-bob", "collide-9999", _TH_DISPATCHED, 0, 0),
            ("u-dave", "collide-9999", _TH_DAVE_DISPATCHED, 1, 0),
            # Handle owned by Alice that collides with Dave's colleague-dispatched handle
            # (Dave inserted before Alice, and _TH_DAVE_DISPATCHED < _TH_ALICE_OWN)
            ("u-dave", "mine-first-8888", _TH_DAVE_DISPATCHED, 0, 0),
            ("u-alice", "mine-first-8888", _TH_ALICE_OWN, 0, 0),
        ],
    )
    con.commit()
    return con


def _configure_colleague_sharing(
    monkeypatch: pytest.MonkeyPatch,
    *,
    tiers: dict[str, str] | None = None,
    removed_users: set[str] | None = None,
    denied_thread_ids: set[str] | None = None,
    error_status_by_thread: dict[str, int] | None = None,
    allowed_foreign_by_user: dict[str, set[str]] | None = None,
) -> Any:
    """Enable multi-user colleague sharing with a single ``create_autospec``
    double on ``dalton_sharing.require_thread_access``."""
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.setattr(app_settings, "SUPABASE_URL", "https://example.supabase.co")

    tier_map = dict(
        tiers or {"u-alice": "internal", "u-bob": "internal", "u-carol": "internal", "u-dave": "internal"}
    )
    removed = set(removed_users or ())
    denied = set(denied_thread_ids or ())
    errors = dict(error_status_by_thread or {})
    allowed_map = (
        {k: set(v) for k, v in allowed_foreign_by_user.items()}
        if allowed_foreign_by_user is not None
        else {k: set(v) for k, v in _DEFAULT_ALLOWED_FOREIGN.items()}
    )

    async def _fake_require_thread_access(
        thread_id: str,
        user_id: str | None,
        channel: str = "web",
        need: str = "read",
        *,
        conn: Any = None,
        owner_id: str | None = None,
        workspace_owner_id: str | None = None,
        workspace_id: str | dict[str, Any] | None = None,
        meta: Any = None,
        is_tail_turn: bool = False,
    ) -> str:
        uid = str(user_id or "").strip()
        if thread_id in errors:
            raise HTTPException(status_code=errors[thread_id], detail="Backend error")
        if uid in removed:
            raise HTTPException(status_code=403, detail="Forbidden")
        if (
            tier_map.get(uid, "external") == "external"
            or thread_id in denied
            or thread_id not in allowed_map.get(uid, set())
        ):
            raise HTTPException(status_code=404, detail="Thread not found")
        return uid

    thread_access_spy = create_autospec(
        _ORIG_REQUIRE_THREAD_ACCESS, side_effect=_fake_require_thread_access
    )
    monkeypatch.setattr(dalton_sharing, "require_thread_access", thread_access_spy)
    return thread_access_spy


@pytest.fixture
def sqlite_handles_pool(monkeypatch: pytest.MonkeyPatch):
    """Patch ``handles_db.pool.get_db_connection`` with ``create_autospec``
    doubles backed by an in-memory SQLite database that executes the real SQL
    produced by ``handles_db.visible``."""
    db_con = _make_sqlite_fixture()
    executed: list[tuple[str, dict[str, Any]]] = []
    last_rows: list[dict[str, Any]] = []

    cursor = create_autospec(psycopg.AsyncCursor, instance=True)

    async def _execute(sql: str, params: dict[str, Any] | None = None) -> None:
        nonlocal last_rows
        executed.append((sql, dict(params or {})))
        sqlite_sql, sqlite_params = _pg_to_sqlite(sql, dict(params or {}))
        raw = db_con.execute(sqlite_sql, sqlite_params).fetchall()
        last_rows = [{**dict(r), "own": bool(r["own"])} for r in raw]

    async def _fetchall() -> list[dict[str, Any]]:
        return list(last_rows)

    cursor.execute.side_effect = _execute
    cursor.fetchall.side_effect = _fetchall

    conn = create_autospec(psycopg.AsyncConnection, instance=True)

    @asynccontextmanager
    async def _cursor_cm(*args: Any, **kwargs: Any):
        yield cursor

    conn.cursor.side_effect = _cursor_cm

    @asynccontextmanager
    async def _get_db_connection(existing_conn: Any = None):
        yield existing_conn or conn

    monkeypatch.setattr(
        handles_db.pool,
        "get_db_connection",
        create_autospec(
            handles_db.pool.get_db_connection,
            side_effect=_get_db_connection,
        ),
    )
    try:
        yield executed, db_con
    finally:
        db_con.close()


@pytest.mark.asyncio
async def test_direct_db_visible_defaults_to_upstream_sql_without_scope(
    sqlite_handles_pool,
    monkeypatch: pytest.MonkeyPatch,
):
    executed, _ = sqlite_handles_pool
    _configure_colleague_sharing(monkeypatch)

    # Outside ``colleague_handle_scope(shared=True)``, direct callers of
    # ``db.visible`` (e.g. migration 173 integration tests) keep upstream's
    # exact SQL even when COLLEAGUE_SHARING is active.
    assert (
        await handles_db.visible(
            "u-alice", shared_workspace_ids=[], handle="tsmc-capex-4001"
        )
        == []
    )
    assert personal_workspace_sql("t.workspace_id") not in executed[-1][0]
    assert "LIMIT 2" in executed[-1][0]

    own = await handles_db.visible(
        "u-alice", shared_workspace_ids=[], handle="alice-own-4003"
    )
    assert [r["thread_id"] for r in own] == [_TH_ALICE_OWN]


@pytest.mark.asyncio
async def test_dispatcher_resolves_colleague_thread_handle_and_third_party_cannot(
    sqlite_handles_pool,
    monkeypatch: pytest.MonkeyPatch,
):
    executed, _ = sqlite_handles_pool
    thread_access_spy = _configure_colleague_sharing(monkeypatch)

    # Dispatcher (Alice) sees her colleague-dispatched thread by current handle
    # and by its superseded placeholder, even though w.user_id='u-bob' and
    # shared_workspace_ids is empty.
    with colleague_handle_scope(shared=True):
        rows = await handles_db.visible(
            "u-alice", shared_workspace_ids=[], handle="tsmc-capex-4001"
        )
    assert [(r["thread_id"], r["workspace_id"], r["handle"], r["own"]) for r in rows] == [
        (_TH_DISPATCHED, _WS_BOB, "tsmc-capex-4001", False)
    ]
    assert "_ws_owner" not in rows[0]
    assert personal_workspace_sql("t.workspace_id") in executed[-1][0]
    assert f"LIMIT {COLLEAGUE_CANDIDATE_LIMIT}" in executed[-1][0]
    assert "t.user_id" not in executed[-1][0]
    thread_access_spy.assert_awaited_once()
    assert thread_access_spy.await_args.args[:2] == (_TH_DISPATCHED, "u-alice")
    assert thread_access_spy.await_args.kwargs["channel"] == "web"
    assert thread_access_spy.await_args.kwargs["need"] == "read"

    with colleague_handle_scope(shared=True):
        superseded = await handles_db.visible(
            "u-alice", shared_workspace_ids=[], handle="thread-4001"
        )
    assert [r["thread_id"] for r in superseded] == [_TH_DISPATCHED]

    # Workspace owner (Bob) still sees the thread under the original rule
    # without incurring a colleague require_thread_access call.
    calls_before_bob = thread_access_spy.await_count
    with colleague_handle_scope(shared=True):
        bob_rows = await handles_db.visible(
            "u-bob", shared_workspace_ids=[], handle="tsmc-capex-4001"
        )
    assert [(r["thread_id"], r["own"]) for r in bob_rows] == [(_TH_DISPATCHED, True)]
    assert thread_access_spy.await_count == calls_before_bob

    # Unrelated third party (Carol) cannot see the colleague-dispatched thread.
    with colleague_handle_scope(shared=True):
        assert (
            await handles_db.visible(
                "u-carol", shared_workspace_ids=[], handle="tsmc-capex-4001"
            )
            == []
        )
        assert (
            await handles_db.visible(
                "u-carol", shared_workspace_ids=[_WS_SHARED], handle="tsmc-capex-4001"
            )
            == []
        )


@pytest.mark.asyncio
async def test_colleague_shared_personal_workspace_own_thread_visible_to_authorized_colleague(
    sqlite_handles_pool,
    monkeypatch: pytest.MonkeyPatch,
):
    executed, _ = sqlite_handles_pool
    thread_access_spy = _configure_colleague_sharing(
        monkeypatch,
        allowed_foreign_by_user={"u-alice": {_TH_BOB_SHARED_WS}},
    )
    monkeypatch.setattr(
        shared_feed,
        "reach_of",
        create_autospec(shared_feed.reach_of, return_value=None),
    )

    # Bob started _TH_BOB_SHARED_WS (t.user_id='u-bob') in Bob's Dalton-shared
    # personal workspace. Alice (allowed by require_thread_access) resolves it
    # by handle; Carol (denied by require_thread_access) cannot.
    with colleague_handle_scope(shared=True):
        alice_rows = await handles_db.visible(
            "u-alice", shared_workspace_ids=[], handle="bob-notes-4008"
        )
    assert [(r["thread_id"], r["workspace_id"], r["handle"], r["own"]) for r in alice_rows] == [
        (_TH_BOB_SHARED_WS, _WS_BOB, "bob-notes-4008", False)
    ]
    assert personal_workspace_sql("t.workspace_id") in executed[-1][0]
    assert "t.user_id" not in executed[-1][0]

    resolved_alice = await handles_svc.resolve("u-alice", "bob-notes-4008")
    assert resolved_alice is not None and resolved_alice.thread_id == _TH_BOB_SHARED_WS

    with colleague_handle_scope(shared=True):
        assert (
            await handles_db.visible(
                "u-carol", shared_workspace_ids=[], handle="bob-notes-4008"
            )
            == []
        )
    assert await handles_svc.resolve("u-carol", "bob-notes-4008") is None
    assert thread_access_spy.await_count >= 2


@pytest.mark.asyncio
async def test_three_candidates_first_two_denied_resolves_third(
    sqlite_handles_pool,
    monkeypatch: pytest.MonkeyPatch,
):
    executed, _ = sqlite_handles_pool
    _configure_colleague_sharing(
        monkeypatch,
        denied_thread_ids={_TH_TRIAGE_1, _TH_TRIAGE_2},
    )
    reach = shared_feed.Reach(org_id="org-1", workspace_ids=frozenset({_WS_SHARED}))
    monkeypatch.setattr(
        shared_feed,
        "reach_of",
        create_autospec(shared_feed.reach_of, return_value=reach),
    )

    # First two candidates in (own DESC, thread_id) order are denied colleague
    # rows; filtering happens BEFORE truncating to 2 so the third readable row
    # is returned instead of being cut off by SQL LIMIT 2.
    with colleague_handle_scope(shared=True):
        rows = await handles_db.visible(
            "u-alice", shared_workspace_ids=[_WS_SHARED], handle="triage-7001"
        )
    assert [r["thread_id"] for r in rows] == [_TH_TRIAGE_3]
    assert f"LIMIT {COLLEAGUE_CANDIDATE_LIMIT}" in executed[-1][0]

    resolved = await handles_svc.resolve("u-alice", "triage-7001")
    assert resolved is not None and resolved.thread_id == _TH_TRIAGE_3


@pytest.mark.asyncio
async def test_three_candidates_one_denied_two_readable_stays_ambiguous(
    sqlite_handles_pool,
    monkeypatch: pytest.MonkeyPatch,
):
    _configure_colleague_sharing(
        monkeypatch,
        denied_thread_ids={_TH_AMBIG_1},
    )
    reach = shared_feed.Reach(org_id="org-1", workspace_ids=frozenset({_WS_SHARED}))
    monkeypatch.setattr(
        shared_feed,
        "reach_of",
        create_autospec(shared_feed.reach_of, return_value=reach),
    )

    # First candidate is denied; second and third are both readable (own=False).
    # Filtering before truncating keeps BOTH readable candidates so resolve()
    # treats the handle as ambiguous (None) rather than opening the second one.
    with colleague_handle_scope(shared=True):
        rows = await handles_db.visible(
            "u-alice", shared_workspace_ids=[_WS_SHARED], handle="ambig-7002"
        )
    assert [r["thread_id"] for r in rows] == [_TH_AMBIG_2, _TH_AMBIG_3]
    assert await handles_svc.resolve("u-alice", "ambig-7002") is None


@pytest.mark.asyncio
async def test_candidate_limit_20_caps_unreadable_colleague_rows(
    sqlite_handles_pool,
    monkeypatch: pytest.MonkeyPatch,
):
    executed, db_con = sqlite_handles_pool
    # Seed 20 denied colleague rows with smaller UUIDs + 1 readable colleague
    # row at position 21 (each with a distinct handle owner to satisfy PK).
    crowded_handle = "crowded-7020"
    readable_tid = "00000000-0000-4000-8000-000000020021"
    for idx in range(1, COLLEAGUE_CANDIDATE_LIMIT + 2):
        owner = f"u-cap-{idx:02d}"
        ws_id = f"66666666-6666-4666-8666-0000000000{idx:02d}"
        tid = f"00000000-0000-4000-8000-0000000200{idx:02d}"
        db_con.execute(
            "INSERT INTO workspaces (workspace_id, user_id, status) VALUES (?, ?, ?)",
            (ws_id, owner, "running"),
        )
        db_con.execute(
            "INSERT INTO conversation_threads (conversation_thread_id, workspace_id, user_id, title) VALUES (?, ?, ?, ?)",
            (tid, ws_id, owner, f"Cap thread {idx}"),
        )
        db_con.execute(
            "INSERT INTO thread_handles (user_id, handle, thread_id, is_current, placeholder) VALUES (?, ?, ?, 1, 0)",
            (owner, crowded_handle, tid),
        )
    db_con.commit()

    thread_access_spy = _configure_colleague_sharing(
        monkeypatch,
        allowed_foreign_by_user={"u-alice": {readable_tid}},
    )
    monkeypatch.setattr(
        shared_feed,
        "reach_of",
        create_autospec(shared_feed.reach_of, return_value=None),
    )

    # SQL LIMIT 20 fetches only the first 20 denied candidates -> unresolved.
    assert await handles_svc.resolve("u-alice", crowded_handle) is None
    assert f"LIMIT {COLLEAGUE_CANDIDATE_LIMIT}" in executed[-1][0]
    assert thread_access_spy.await_count == COLLEAGUE_CANDIDATE_LIMIT


@pytest.mark.asyncio
async def test_transient_503_from_require_thread_access_propagates_not_skipped(
    sqlite_handles_pool,
    monkeypatch: pytest.MonkeyPatch,
):
    _configure_colleague_sharing(
        monkeypatch,
        error_status_by_thread={_TH_TRIAGE_1: 503},
    )
    reach = shared_feed.Reach(org_id="org-1", workspace_ids=frozenset({_WS_SHARED}))
    monkeypatch.setattr(
        shared_feed,
        "reach_of",
        create_autospec(shared_feed.reach_of, return_value=reach),
    )

    # Candidate #1 raises 503 (transient backend error); candidate #3 is readable.
    # Only 403/404 denials may skip a row; 503 must propagate instead of silently
    # falling through to another thread.
    with pytest.raises(HTTPException) as exc_info:
        await handles_svc.resolve("u-alice", "triage-7001")
    assert exc_info.value.status_code == 503


@pytest.mark.asyncio
async def test_computer_token_real_path_cannot_resolve_colleague_or_shared_handles(
    sqlite_handles_pool,
    monkeypatch: pytest.MonkeyPatch,
):
    executed, _ = sqlite_handles_pool
    _configure_colleague_sharing(monkeypatch)
    # Real reach_of returns _WS_SHARED so the test would fail if shared=False
    # were ignored on either the upstream shared branch or the Dalton branch.
    reach = shared_feed.Reach(org_id="org-1", workspace_ids=frozenset({_WS_SHARED}))
    monkeypatch.setattr(
        shared_feed,
        "reach_of",
        create_autospec(shared_feed.reach_of, return_value=reach),
    )

    # Same internal member Alice via web session (shared=True): resolves her
    # colleague-dispatched thread, Bob's Dalton-shared thread, and her shared thread.
    web_colleague = await handles_svc.resolve("u-alice", "tsmc-capex-4001", shared=True)
    assert web_colleague is not None and web_colleague.thread_id == _TH_DISPATCHED
    web_bob = await handles_svc.resolve("u-alice", "bob-notes-4008", shared=True)
    assert web_bob is not None and web_bob.thread_id == _TH_BOB_SHARED_WS
    web_shared = await handles_svc.resolve("u-alice", "shared-alice-4006", shared=True)
    assert web_shared is not None and web_shared.thread_id == _TH_SHARED_ALICE

    # Same internal member Alice via computer token (shared=False): cannot
    # resolve colleague or shared-workspace threads, and SQL omits the Dalton
    # personal_workspace_sql branch while keeping LIMIT 2.
    assert await handles_svc.resolve("u-alice", "tsmc-capex-4001", shared=False) is None
    assert personal_workspace_sql("t.workspace_id") not in executed[-1][0]
    assert "LIMIT 2" in executed[-1][0]
    assert await handles_svc.resolve("u-alice", "bob-notes-4008", shared=False) is None
    assert await handles_svc.resolve("u-alice", "shared-alice-4006", shared=False) is None

    # Computer token still resolves Alice's own workspace handle.
    own = await handles_svc.resolve("u-alice", "alice-own-4003", shared=False)
    assert own is not None and own.thread_id == _TH_ALICE_OWN

    # Also verify through the real GET /api/v1/threads/by-handle/{handle} route:
    # session Principal -> 200, computer Principal -> 404.
    from src.server.app.threads import router

    app = create_test_app(router)
    session_principal = Principal("u-alice", "session")
    computer_principal = Principal(
        "u-alice", "computer", scopes=cli_tokens.SCOPES, computer_id="computer-1"
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        app.dependency_overrides[get_principal] = lambda: session_principal
        resp_session = await client.get("/api/v1/threads/by-handle/tsmc-capex-4001")
        assert resp_session.status_code == 200
        assert resp_session.json()["thread_id"] == _TH_DISPATCHED

        app.dependency_overrides[get_principal] = lambda: computer_principal
        resp_computer = await client.get("/api/v1/threads/by-handle/tsmc-capex-4001")
        assert resp_computer.status_code == 404


@pytest.mark.asyncio
async def test_dispatcher_downgraded_to_external_cannot_resolve_colleague_handle(
    sqlite_handles_pool,
    monkeypatch: pytest.MonkeyPatch,
):
    thread_access_spy = _configure_colleague_sharing(
        monkeypatch,
        tiers={"u-alice": "external", "u-bob": "internal"},
    )
    monkeypatch.setattr(
        shared_feed,
        "reach_of",
        create_autospec(shared_feed.reach_of, return_value=None),
    )

    # Alice was previously the dispatcher (t.user_id='u-alice' in Bob's workspace),
    # then downgraded to external -> require_thread_access rejects with 404.
    with colleague_handle_scope(shared=True):
        assert (
            await handles_db.visible(
                "u-alice", shared_workspace_ids=[], handle="tsmc-capex-4001"
            )
            == []
        )
    thread_access_spy.assert_awaited_once()
    assert await handles_svc.resolve("u-alice", "tsmc-capex-4001") is None

    # External caller still resolves handles in their own workspace without
    # calling require_thread_access on own-workspace rows.
    calls_before_own = thread_access_spy.await_count
    own = await handles_svc.resolve("u-alice", "alice-own-4003")
    assert own is not None and own.thread_id == _TH_ALICE_OWN
    assert thread_access_spy.await_count == calls_before_own


@pytest.mark.asyncio
async def test_foreign_workspace_row_with_own_handle_still_checked_by_require_thread_access(
    sqlite_handles_pool,
    monkeypatch: pytest.MonkeyPatch,
):
    # Even when a foreign workspace row has th.user_id == caller (own=True),
    # it is NOT caller's workspace and NOT in shared_workspace_ids, so it must
    # still pass through require_thread_access (no own-handle skip).
    thread_access_spy = _configure_colleague_sharing(
        monkeypatch,
        denied_thread_ids={_TH_FOREIGN_OWN_HANDLE},
    )
    with colleague_handle_scope(shared=True):
        assert (
            await handles_db.visible(
                "u-alice", shared_workspace_ids=[], handle="foreign-own-4007"
            )
            == []
        )
    thread_access_spy.assert_awaited_once()
    assert thread_access_spy.await_args.args[:2] == (_TH_FOREIGN_OWN_HANDLE, "u-alice")


@pytest.mark.asyncio
async def test_removed_shared_workspace_member_cannot_resolve(
    sqlite_handles_pool,
    monkeypatch: pytest.MonkeyPatch,
):
    _configure_colleague_sharing(monkeypatch)
    monkeypatch.setattr(
        shared_feed,
        "reach_of",
        create_autospec(shared_feed.reach_of, return_value=None),
    )

    # While Alice is still a member of _WS_SHARED, she resolves her thread there.
    with colleague_handle_scope(shared=True):
        member_rows = await handles_db.visible(
            "u-alice", shared_workspace_ids=[_WS_SHARED], handle="shared-alice-4006"
        )
    assert [r["thread_id"] for r in member_rows] == [_TH_SHARED_ALICE]

    # After Alice is removed from _WS_SHARED (shared_workspace_ids=[]), even though
    # t.user_id='u-alice' remains on the row and COLLEAGUE_SHARING is active, she
    # cannot resolve it.
    with colleague_handle_scope(shared=True):
        assert (
            await handles_db.visible(
                "u-alice", shared_workspace_ids=[], handle="shared-alice-4006"
            )
            == []
        )
    assert await handles_svc.resolve("u-alice", "shared-alice-4006") is None


@pytest.mark.asyncio
async def test_colleague_sharing_capability_off_omits_colleague_branch_and_keeps_own_handles(
    sqlite_handles_pool,
    monkeypatch: pytest.MonkeyPatch,
):
    executed, _ = sqlite_handles_pool
    # Case 1: standalone core profile (COLLEAGUE_SHARING default False) with local auth.
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")

    with colleague_handle_scope(shared=True):
        assert (
            await handles_db.visible(
                "u-alice", shared_workspace_ids=[], handle="tsmc-capex-4001"
            )
            == []
        )
    assert personal_workspace_sql("t.workspace_id") not in executed[-1][0]
    assert "t.user_id" not in executed[-1][0]
    assert "LIMIT 2" in executed[-1][0]

    with colleague_handle_scope(shared=True):
        own_rows = await handles_db.visible(
            "u-alice", shared_workspace_ids=[], handle="alice-own-4003"
        )
    assert [r["thread_id"] for r in own_rows] == [_TH_ALICE_OWN]
    assert personal_workspace_sql("t.workspace_id") not in executed[-1][0]
    assert "LIMIT 2" in executed[-1][0]

    # Case 2: Everflow profile with COLLEAGUE_SHARING capability explicitly off.
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.setattr(
        dalton_caps,
        "has_capability",
        create_autospec(dalton_caps.has_capability, return_value=False),
    )
    with colleague_handle_scope(shared=True):
        assert (
            await handles_db.visible(
                "u-alice", shared_workspace_ids=[], handle="tsmc-capex-4001"
            )
            == []
        )
    assert personal_workspace_sql("t.workspace_id") not in executed[-1][0]
    assert "LIMIT 2" in executed[-1][0]

    # Case 3: Upstream-only schema / single-user OSS (no DALTON_AUTH_MODE),
    # matching tests/integration/test_173_thread_handles_migration.py.
    monkeypatch.delenv("DALTON_AUTH_MODE", raising=False)
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    with colleague_handle_scope(shared=True):
        own_oss = await handles_db.visible(
            "u-alice", shared_workspace_ids=[], handle="alice-own-4003"
        )
    assert [r["thread_id"] for r in own_oss] == [_TH_ALICE_OWN]
    assert personal_workspace_sql("t.workspace_id") not in executed[-1][0]
    assert "LIMIT 2" in executed[-1][0]


@pytest.mark.asyncio
async def test_deleted_colleague_workspace_remains_hidden_from_dispatcher(
    sqlite_handles_pool,
    monkeypatch: pytest.MonkeyPatch,
):
    _configure_colleague_sharing(monkeypatch)
    # Ensures ``AND w.status <> 'deleted'`` still gates the OR'd colleague clause.
    with colleague_handle_scope(shared=True):
        assert (
            await handles_db.visible(
                "u-alice", shared_workspace_ids=[], handle="old-note-4002"
            )
            == []
        )


@pytest.mark.asyncio
async def test_thread_id_lookup_and_existing_visibility_rules_preserved(
    sqlite_handles_pool,
    monkeypatch: pytest.MonkeyPatch,
):
    _configure_colleague_sharing(monkeypatch)

    # thread_id lookup obeys the exact same rule: dispatcher sees it, Carol does not.
    with colleague_handle_scope(shared=True):
        alice_by_id = await handles_db.visible(
            "u-alice", shared_workspace_ids=[], thread_id=_TH_DISPATCHED
        )
        assert [r["thread_id"] for r in alice_by_id] == [_TH_DISPATCHED]
        assert (
            await handles_db.visible(
                "u-carol", shared_workspace_ids=[], thread_id=_TH_DISPATCHED
            )
            == []
        )

        # Own workspace with NULL t.user_id stays visible to owner and hidden from others.
        assert [
            r["thread_id"]
            for r in await handles_db.visible(
                "u-alice", shared_workspace_ids=[], handle="alice-own-4003"
            )
        ] == [_TH_ALICE_OWN]
        assert (
            await handles_db.visible(
                "u-bob", shared_workspace_ids=[], handle="alice-own-4003"
            )
            == []
        )

        # Shared workspace: shared thread visible only when workspace is in shared_workspace_ids.
        assert [
            r["thread_id"]
            for r in await handles_db.visible(
                "u-carol", shared_workspace_ids=[_WS_SHARED], handle="shared-pub-4004"
            )
        ] == [_TH_SHARED_PUB]
        assert (
            await handles_db.visible(
                "u-carol", shared_workspace_ids=[], handle="shared-pub-4004"
            )
            == []
        )

        # Shared workspace private thread: visible to starter (Bob) when member,
        # hidden from Carol, and hidden from Bob if removed from shared_workspace_ids.
        assert [
            r["thread_id"]
            for r in await handles_db.visible(
                "u-bob", shared_workspace_ids=[_WS_SHARED], handle="bob-priv-4005"
            )
        ] == [_TH_SHARED_PRIV]
        assert (
            await handles_db.visible(
                "u-carol", shared_workspace_ids=[_WS_SHARED], handle="bob-priv-4005"
            )
            == []
        )
        assert (
            await handles_db.visible(
                "u-bob", shared_workspace_ids=[], handle="bob-priv-4005"
            )
            == []
        )


@pytest.mark.asyncio
async def test_service_resolve_own_handle_priority_and_ambiguity(
    sqlite_handles_pool,
    monkeypatch: pytest.MonkeyPatch,
):
    executed, db_con = sqlite_handles_pool
    _configure_colleague_sharing(monkeypatch)
    monkeypatch.setattr(
        shared_feed,
        "reach_of",
        create_autospec(shared_feed.reach_of, return_value=None),
    )

    # Dispatcher resolves colleague-dispatched handle (case-insensitive).
    resolved = await handles_svc.resolve("u-alice", " TSMC-Capex-4001 ")
    assert resolved == handles_svc.HandledThread(
        thread_id=_TH_DISPATCHED,
        workspace_id=_WS_BOB,
        handle="tsmc-capex-4001",
        title="TSMC capex",
    )

    # Unrelated third party gets None.
    assert await handles_svc.resolve("u-carol", "tsmc-capex-4001") is None

    # Caller's own handle wins over a colliding colleague-dispatched handle
    # even though _TH_ALICE_OWN > _TH_DAVE_DISPATCHED and Dave's row was
    # inserted first.
    assert _TH_ALICE_OWN > _TH_DAVE_DISPATCHED
    preferred = await handles_svc.resolve("u-alice", "mine-first-8888")
    assert preferred is not None and preferred.thread_id == _TH_ALICE_OWN

    # Guard against vacuous pass: removing ``own DESC, `` from the executed SQL
    # would rank Dave's colleague thread (own=False) first instead of Alice's.
    last_sql, last_params = executed[-1]
    assert "ORDER BY own DESC, t.conversation_thread_id" in last_sql
    without_own_desc = last_sql.replace(
        "ORDER BY own DESC, t.conversation_thread_id",
        "ORDER BY t.conversation_thread_id",
    )
    sqlite_sql, sqlite_params = _pg_to_sqlite(without_own_desc, last_params)
    unordered_rows = [dict(r) for r in db_con.execute(sqlite_sql, sqlite_params).fetchall()]
    assert unordered_rows[0]["thread_id"] == _TH_DAVE_DISPATCHED
    assert not bool(unordered_rows[0]["own"])

    # Two colliding colleague-dispatched handles (neither filed under caller) stay ambiguous.
    assert await handles_svc.resolve("u-alice", "collide-9999") is None
