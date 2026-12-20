"""Unit tests for admin read-only feedback API (``GET /api/v1/dalton/feedback``).

All test doubles use ``unittest.mock.create_autospec``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any
from unittest.mock import create_autospec

import psycopg
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.config import settings as app_settings
from src.dalton import auth_guards, sharing
from src.dalton.app import feedback_router
from src.dalton.capabilities import CORE_CAPABILITY, DALTON_ROUTE_CAPABILITY_REGISTRY
from src.dalton.database import feedback as feedback_db
from src.server.database import pool as db_pool_mod
from src.server.utils.api import get_current_user_id


def _make_app(caller_uid: str) -> FastAPI:
    app = FastAPI()
    app.include_router(feedback_router.router)
    app.dependency_overrides[get_current_user_id] = lambda: caller_uid
    return app


def _setup_multiuser(
    monkeypatch: pytest.MonkeyPatch,
    *,
    tier: str,
) -> Any:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")

    async def _fake_tier(_uid: str | None) -> str:
        return tier

    tier_mock = create_autospec(auth_guards._default_get_user_tier, side_effect=_fake_tier)
    monkeypatch.setattr(auth_guards, "_default_get_user_tier", tier_mock)
    return tier_mock


def _make_autospec_db(rows: list[dict[str, Any]]) -> tuple[Any, Any]:
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False
    cur.fetchall.return_value = rows
    conn.cursor.return_value = cur

    @asynccontextmanager
    async def _get_conn(_existing: Any = None):
        yield conn

    get_conn_mock = create_autospec(db_pool_mod.get_db_connection, side_effect=_get_conn)
    return get_conn_mock, cur


def test_feedback_route_registered_as_core_capability() -> None:
    assert (
        DALTON_ROUTE_CAPABILITY_REGISTRY[("feedback_router.py", "list_feedback_endpoint")]
        is CORE_CAPABILITY
    )


@pytest.mark.parametrize("tier", ["internal", "external"])
def test_non_admin_member_receives_403(
    monkeypatch: pytest.MonkeyPatch,
    tier: str,
) -> None:
    _setup_multiuser(monkeypatch, tier=tier)
    list_mock = create_autospec(feedback_db.list_conversation_feedback, return_value=[])
    monkeypatch.setattr(feedback_router, "list_conversation_feedback", list_mock)

    resp = TestClient(_make_app("member-1")).get("/api/v1/dalton/feedback")

    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == auth_guards.ADMIN_REQUIRED_CODE
    list_mock.assert_not_awaited()


def test_admin_receives_feedback_sorted_desc_and_filtered_by_rating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_multiuser(monkeypatch, tier="admin")
    newer = datetime(2026, 12, 20, 15, 30, tzinfo=timezone.utc)
    older = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
    db_rows = [
        {
            "conversation_feedback_id": "fb-2",
            "created_at": newer,
            "user_id": "u-2",
            "member_name": "Alice Lin",
            "member_email": "alice@example.test",
            "conversation_thread_id": "thread-2",
            "workspace_id": "ws-2",
            "thread_title": "Q4 Earnings Review",
            "turn_index": 3,
            "rating": "thumbs_down",
            "issue_categories": ["Incorrect data or numbers"],
            "comment": "Revenue figure is off by 10%.",
            "consent_human_review": True,
        },
        {
            "conversation_feedback_id": "fb-1",
            "created_at": older,
            "user_id": "u-1",
            "member_name": "   ",
            "member_email": "bob@example.test",
            "conversation_thread_id": "thread-1",
            "workspace_id": "ws-1",
            "thread_title": "  ",
            "turn_index": 1,
            "rating": "thumbs_up",
            "issue_categories": None,
            "comment": None,
            "consent_human_review": False,
        },
    ]
    get_conn_mock, cur = _make_autospec_db(db_rows)
    monkeypatch.setattr(feedback_db, "get_db_connection", get_conn_mock)
    access_mock = create_autospec(sharing.require_thread_reader, return_value="owner")
    monkeypatch.setattr(feedback_router, "require_thread_reader", access_mock)

    client = TestClient(_make_app("admin-1"))

    resp_all = client.get("/api/v1/dalton/feedback")
    assert resp_all.status_code == 200
    items = resp_all.json()["items"]
    assert [item["feedback_id"] for item in items] == ["fb-2", "fb-1"]
    assert items[0] == {
        "feedback_id": "fb-2",
        "created_at": newer.isoformat(),
        "member_display_name": "Alice Lin",
        "thread_id": "thread-2",
        "thread_title": "Q4 Earnings Review",
        "thread_readable": True,
        "turn_index": 3,
        "rating": "thumbs_down",
        "issue_categories": ["Incorrect data or numbers"],
        "comment": "Revenue figure is off by 10%.",
        "consent_human_review": True,
    }
    assert "workspace_id" not in items[0]
    assert items[1]["member_display_name"] == "bob@example.test"
    assert items[1]["thread_title"] is None
    assert items[1]["thread_readable"] is True
    assert items[1]["issue_categories"] == []
    assert items[1]["consent_human_review"] is False

    sql_all, params_all = cur.execute.call_args_list[0].args
    assert "ORDER BY f.created_at DESC" in sql_all
    assert "WHERE f.rating = %s" not in sql_all
    assert params_all == (100,)

    # Filter by rating=thumbs_down
    cur.fetchall.return_value = [db_rows[0]]
    resp_down = client.get("/api/v1/dalton/feedback?rating=thumbs_down")
    assert resp_down.status_code == 200
    assert [item["feedback_id"] for item in resp_down.json()["items"]] == ["fb-2"]
    sql_down, params_down = cur.execute.call_args_list[1].args
    assert "WHERE f.rating = %s" in sql_down
    assert "ORDER BY f.created_at DESC" in sql_down
    assert params_down == ("thumbs_down", 100)

    # Filter by rating=thumbs_up
    cur.fetchall.return_value = [db_rows[1]]
    resp_up = client.get("/api/v1/dalton/feedback?rating=thumbs_up&limit=25")
    assert resp_up.status_code == 200
    assert [item["feedback_id"] for item in resp_up.json()["items"]] == ["fb-1"]
    sql_up, params_up = cur.execute.call_args_list[2].args
    assert "WHERE f.rating = %s" in sql_up
    assert params_up == ("thumbs_up", 25)


def test_unreadable_thread_redacts_title_and_checks_each_thread_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_multiuser(monkeypatch, tier="admin")
    ts = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    items_from_db = [
        {
            "feedback_id": "fb-readable-1",
            "created_at": ts.isoformat(),
            "member_display_name": "Alice",
            "thread_id": "t-r1",
            "workspace_id": "ws-readable",
            "thread_title": "Public Thesis",
            "turn_index": 1,
            "rating": "thumbs_down",
            "issue_categories": ["Outdated information"],
            "comment": "Old quarter data.",
            "consent_human_review": False,
        },
        {
            "feedback_id": "fb-hidden",
            "created_at": ts.isoformat(),
            "member_display_name": "Charlie",
            "thread_id": "t-h1",
            "workspace_id": "ws-readable",
            "thread_title": "Private Deal Memo",
            "turn_index": 2,
            "rating": "thumbs_down",
            "issue_categories": ["Flawed analysis"],
            "comment": "Missed key risk.",
            "consent_human_review": True,
        },
        {
            "feedback_id": "fb-readable-2",
            "created_at": ts.isoformat(),
            "member_display_name": "Bob",
            "thread_id": "t-r1",
            "workspace_id": "ws-readable",
            "thread_title": "Follow-up Check",
            "turn_index": 4,
            "rating": "thumbs_up",
            "issue_categories": [],
            "comment": "Helpful.",
            "consent_human_review": False,
        },
    ]
    list_mock = create_autospec(
        feedback_db.list_conversation_feedback,
        return_value=items_from_db,
    )
    monkeypatch.setattr(feedback_router, "list_conversation_feedback", list_mock)

    async def _check_access(
        thread_id: str,
        user_id: str | None,
        *,
        conn: Any = None,
        owner_id: str | None = None,
        workspace_owner_id: str | None = None,
        workspace_id: str | dict[str, Any] | None = None,
    ) -> str:
        del user_id, conn, owner_id, workspace_owner_id, workspace_id
        # A private side-chat fork sits in a readable workspace but is still 404.
        if thread_id == "t-h1":
            raise HTTPException(status_code=404, detail="Thread not found")
        return "owner"

    access_mock = create_autospec(
        sharing.require_thread_reader,
        side_effect=_check_access,
    )
    monkeypatch.setattr(feedback_router, "require_thread_reader", access_mock)

    resp = TestClient(_make_app("admin-1")).get("/api/v1/dalton/feedback")
    assert resp.status_code == 200
    body_items = resp.json()["items"]
    assert len(body_items) == 3

    assert body_items[0]["thread_readable"] is True
    assert body_items[0]["thread_title"] == "Public Thesis"
    assert "workspace_id" not in body_items[0]

    assert body_items[1]["thread_readable"] is False
    assert body_items[1]["thread_title"] is None
    assert "workspace_id" not in body_items[1]
    assert body_items[1]["rating"] == "thumbs_down"
    assert body_items[1]["issue_categories"] == ["Flawed analysis"]
    assert body_items[1]["comment"] == "Missed key risk."
    assert body_items[1]["created_at"] == ts.isoformat()
    assert body_items[1]["member_display_name"] == "Charlie"

    assert body_items[2]["thread_readable"] is True
    assert body_items[2]["thread_title"] == "Follow-up Check"
    assert "workspace_id" not in body_items[2]

    assert access_mock.await_count == 2
    access_mock.assert_any_await("t-r1", "admin-1", workspace_id="ws-readable")
    access_mock.assert_any_await("t-h1", "admin-1", workspace_id="ws-readable")


def test_invalid_rating_returns_422(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_multiuser(monkeypatch, tier="admin")
    list_mock = create_autospec(feedback_db.list_conversation_feedback, return_value=[])
    monkeypatch.setattr(feedback_router, "list_conversation_feedback", list_mock)

    resp = TestClient(_make_app("admin-1")).get("/api/v1/dalton/feedback?rating=invalid")
    assert resp.status_code == 422
    list_mock.assert_not_awaited()
