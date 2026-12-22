"""Unit tests for Dalton batch A (step 2): ``d093``, ``shared`` double-write,
``checks_thread_senders``, ``Access.checks_senders``, and per-turn sender
verification across single-user, cross-user, and non-human/system turns.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import fields
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec, patch

import psycopg
import pytest
from alembic.operations import Operations
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request as StarletteRequest

from src.dalton import access_tiers
from src.dalton import auth as dalton_auth
from src.dalton import channel_action_tokens as cat
from src.dalton import settings as dalton_settings
from src.dalton import sharing as dalton_sharing
from src.dalton import sharing_hooks
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.migrations.versions import d093_workspace_sharing_shared_col as d093
from src.server.app.threads import tasks as tasks_app
from src.server.database import conversation as conv_db
from src.server.database.conversation import senders
from src.server.database.conversation.replay_rows import ThreadRows
from src.server.database.home_workspace import (
    HOME_STAND_IN_KEY,
    get_home_stand_in_id,
    get_home_workspace_id,
)
from src.server.database.runs import lifecycle as tl_db
from src.server.database.runs import subagent_runs as sr_db
from src.server.dependencies import principal as principal_mod
from src.server.dependencies.principal import Principal
from src.server.handlers import chat as chat_handlers
from src.server.handlers import checkpoint_handler as ch
from src.server.models.chat import ChatRequest, HITLDecision, HITLResponse, SubagentMessageRequest
from src.server.services import cancel_dispatch
from src.server.services.forks import service as forks_service
from src.server.services.history.replay import pages as replay_pages
from src.server.services.history.replay.borrowed import PagePart, ThreadPage
from src.server.services.history.replay.lines import line_of
from src.server.services.shared_workspaces import turn as shared_turn
from src.server.services.shared_workspaces import viewer as shared_viewer
from src.server.services.shared_workspaces.access import Access, SharedAccess
from src.server.services.shared_workspaces.turns import (
    refuse_others_retry,
    refuse_others_review,
    refuse_others_task,
    refuse_others_turns,
    stop_target,
)
from tests.conftest import create_test_app

OWNER_B = "owner-b-internal"
COLLEAGUE_A = "colleague-a-internal"
EXTERNAL_U = "external-u"
HOLDER_ID = "shared-5f193e9b-ead2-45b8-8b78-d5b8c2668cc6"
WS_NORMAL = "11111111-1111-4111-8111-111111111111"
THREAD_ID = "22222222-2222-4222-8222-222222222222"
RUN_ID = "33333333-3333-4333-8333-333333333333"
REQ_KEY = "44444444-4444-4444-8444-444444444444"


class TestD093MigrationShape:
    def test_revision_chain_and_sql(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert d093.revision == "d093"
        assert d093.down_revision == "d092"

        executed: list[Any] = []
        fake_op = create_autospec(Operations, instance=True)
        fake_op.execute.side_effect = lambda stmt: executed.append(stmt)
        monkeypatch.setattr(d093, "op", fake_op)
        monkeypatch.setenv("DALTON_HOME_WORKSPACE_ALIASES", "u1:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
        dalton_settings.get_home_workspace_aliases.cache_clear()
        try:
            d093.upgrade()
            assert any(
                "ADD COLUMN IF NOT EXISTS shared BOOLEAN NOT NULL DEFAULT FALSE" in str(s)
                for s in executed
            )
            backfill = str(executed[-1])
            assert "UPDATE dalton_workspace_sharing s" in backfill
            assert "SET shared = TRUE" in backfill
            assert "s.web_access = 'rw'" in backfill
            assert "former_home" in backfill
            assert "home_stand_in" in backfill
            assert "unbound" in backfill
            assert "alias_uid_0" in backfill

            executed.clear()
            d093.downgrade()
            assert any("DROP COLUMN IF EXISTS shared" in str(s) for s in executed)
        finally:
            dalton_settings.get_home_workspace_aliases.cache_clear()


class TestSharedDoubleWrite:
    @pytest.mark.asyncio
    async def test_upsert_writes_shared_true_for_rw_and_false_for_hidden(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        executed: list[tuple[str, tuple[Any, ...]]] = []
        fake_cur = create_autospec(psycopg.AsyncCursor, instance=True)
        fake_conn = create_autospec(psycopg.AsyncConnection, instance=True)

        async def _exec(sql: str, params: tuple[Any, ...] = ()) -> None:
            executed.append((sql, params))

        fake_cur.execute.side_effect = _exec
        fake_cur.fetchone.return_value = {
            "workspace_id": WS_NORMAL,
            "cos_access": "ro",
            "web_access": "rw",
            "updated_by": OWNER_B,
            "updated_at": datetime(2026, 12, 23, tzinfo=UTC),
        }

        @asynccontextmanager
        async def _cur_ctx(*args: Any, **kwargs: Any):
            yield fake_cur

        @asynccontextmanager
        async def _tx_ctx():
            yield None

        @asynccontextmanager
        async def _db_ctx(conn: Any = None):
            yield fake_conn

        fake_conn.cursor.side_effect = _cur_ctx
        fake_conn.transaction.side_effect = _tx_ctx
        monkeypatch.setattr(
            dalton_sharing,
            "get_db_connection",
            create_autospec(dalton_sharing.get_db_connection, side_effect=_db_ctx),
        )

        await dalton_sharing.upsert_workspace_sharing(WS_NORMAL, web_access="rw", updated_by=OWNER_B)
        sql, params = executed[-1]
        assert "shared" in sql
        assert "shared = EXCLUDED.shared" in sql
        assert params == (WS_NORMAL, "rw", "rw", True, OWNER_B)

        await dalton_sharing.upsert_workspace_sharing(
            WS_NORMAL, web_access="hidden", updated_by=OWNER_B
        )
        _, params = executed[-1]
        assert params == (WS_NORMAL, "hidden", "hidden", False, OWNER_B)

        # Legacy request carrying only cos_access does NOT open sharing (sets shared=False).
        await dalton_sharing.upsert_workspace_sharing(WS_NORMAL, cos_access="rw", updated_by=OWNER_B)
        _, params = executed[-1]
        assert params == (WS_NORMAL, "hidden", "hidden", False, OWNER_B)

    def test_member_transfer_former_home_writes_shared_false(self) -> None:
        src = Path("src/dalton/database/member_transfer_sql.py").read_text(encoding="utf-8")
        idx = src.index("INSERT INTO dalton_workspace_sharing")
        snippet = src[idx : idx + 600]
        assert "shared" in snippet
        assert "shared = FALSE" in snippet


class TestChecksSendersPropertyAndEntryPoint:
    def test_access_checks_senders(self) -> None:
        assert Access(OWNER_B).checks_senders is False
        assert Access(OWNER_B, multi_sender=True).checks_senders is True
        shared = create_autospec(SharedAccess, instance=True)
        assert Access(HOLDER_ID, shared=shared).checks_senders is True
        assert Access(HOLDER_ID, shared=shared, multi_sender=False).checks_senders is True

    def test_replay_rows_has_no_extra_fields(self) -> None:
        names = {f.name for f in fields(ThreadRows)}
        assert "workspace_status" not in names
        assert "workspace_config" not in names

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("owner_id", "ws_owner", "ws_id", "ws_cfg", "ws_status", "tier", "multiuser", "expected"),
        [
            (OWNER_B, OWNER_B, WS_NORMAL, {}, "active", "internal", False, False),
            (OWNER_B, OWNER_B, WS_NORMAL, {}, "active", "internal", True, True),
            (OWNER_B, OWNER_B, WS_NORMAL, {}, "active", "admin", True, True),
            (COLLEAGUE_A, OWNER_B, WS_NORMAL, {}, "active", "internal", False, True),
            (EXTERNAL_U, EXTERNAL_U, WS_NORMAL, {}, "active", "external", True, False),
            (COMPANY_SYSTEM_USER_ID, COMPANY_SYSTEM_USER_ID, WS_NORMAL, {}, "active", "company", True, False),
            (HOLDER_ID, HOLDER_ID, WS_NORMAL, {}, "active", "unknown", False, True),
            (OWNER_B, OWNER_B, get_home_workspace_id(OWNER_B), {}, "active", "internal", True, False),
            (OWNER_B, OWNER_B, get_home_stand_in_id(OWNER_B), {}, "active", "internal", True, False),
            (OWNER_B, OWNER_B, WS_NORMAL, {HOME_STAND_IN_KEY: True}, "active", "internal", True, False),
            (OWNER_B, OWNER_B, WS_NORMAL, {"former_home": True}, "active", "internal", True, False),
            (OWNER_B, OWNER_B, WS_NORMAL, {}, "unbound", "internal", True, False),
        ],
    )
    async def test_checks_thread_senders_meta(
        self,
        monkeypatch: pytest.MonkeyPatch,
        owner_id: str,
        ws_owner: str,
        ws_id: str,
        ws_cfg: dict[str, Any],
        ws_status: str,
        tier: str,
        multiuser: bool,
        expected: bool,
    ) -> None:
        monkeypatch.setattr(
            dalton_settings,
            "is_dalton_multiuser_auth_enabled",
            create_autospec(dalton_settings.is_dalton_multiuser_auth_enabled, return_value=multiuser),
        )
        # Explicitly verify independent of COLLEAGUE_SHARING capability
        monkeypatch.setattr(
            dalton_settings,
            "is_dalton_sharing_auth_enabled",
            create_autospec(dalton_settings.is_dalton_sharing_auth_enabled, return_value=False),
        )
        monkeypatch.setattr(
            access_tiers,
            "classify_owner_tier",
            create_autospec(access_tiers.classify_owner_tier, return_value=tier),
        )
        meta = {
            "user_id": owner_id,
            "workspace_owner_id": ws_owner,
            "workspace_id": ws_id,
            "workspace_config": ws_cfg,
            "workspace_status": ws_status,
        }
        assert await sharing_hooks.checks_thread_senders(meta) is expected
        assert await sharing_hooks.checks_thread_senders(None) is False


class TestSubagentSteerAttribution:
    @pytest.mark.asyncio
    async def test_single_user_subagent_steer_checks_owner_without_sender_tag(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        meta = {
            "user_id": OWNER_B,
            "workspace_owner_id": OWNER_B,
            "workspace_id": WS_NORMAL,
            "workspace_config": {},
            "workspace_status": "active",
        }
        monkeypatch.setattr(
            conv_db,
            "get_thread_auth_meta",
            create_autospec(conv_db.get_thread_auth_meta, return_value=meta),
        )
        orig_turn_access = tasks_app.turn_access
        monkeypatch.setattr(
            tasks_app,
            "turn_access",
            create_autospec(
                orig_turn_access, return_value=Access(OWNER_B, multi_sender=True)
            ),
        )
        monkeypatch.setattr(
            forks_service,
            "check_colleague_workspace_write",
            create_autospec(forks_service.check_colleague_workspace_write, return_value=None),
        )
        refuse_spy = create_autospec(tasks_app.refuse_others_task, return_value=None)
        monkeypatch.setattr(tasks_app, "refuse_others_task", refuse_spy)
        member_sender_spy = create_autospec(
            shared_turn.member_sender,
            return_value=shared_turn.MemberSender(OWNER_B, "Owner (abc123)"),
        )
        monkeypatch.setattr(shared_turn, "member_sender", member_sender_spy)
        steer_spy = create_autospec(chat_handlers.steer_subagent, return_value={"ok": True})
        monkeypatch.setattr(chat_handlers, "steer_subagent", steer_spy)

        monkeypatch.setattr(
            sharing_hooks,
            "thread_has_other_senders",
            create_autospec(sharing_hooks.thread_has_other_senders, return_value=False),
        )
        res = await tasks_app.send_subagent_message(
            thread_id=THREAD_ID,
            task_id="t1",
            request=SubagentMessageRequest(content="continue"),
            x_user_id=OWNER_B,
        )
        assert res == {"ok": True}
        refuse_spy.assert_awaited_once_with(THREAD_ID, "t1", OWNER_B)
        member_sender_spy.assert_not_awaited()
        assert steer_spy.await_args.kwargs["written_by"] is None

        # Non-multi-sender personal thread keeps written_by=None and skips refuse_others_task.
        refuse_spy.reset_mock()
        member_sender_spy.reset_mock()
        steer_spy.reset_mock()
        monkeypatch.setattr(
            tasks_app,
            "turn_access",
            create_autospec(
                orig_turn_access, return_value=Access(OWNER_B, multi_sender=False)
            ),
        )
        res2 = await tasks_app.send_subagent_message(
            thread_id=THREAD_ID,
            task_id="t1",
            request=SubagentMessageRequest(content="continue"),
            x_user_id=OWNER_B,
        )
        assert res2 == {"ok": True}
        refuse_spy.assert_not_awaited()
        member_sender_spy.assert_not_awaited()
        assert steer_spy.await_args.kwargs["written_by"] is None


class TestSingleUserAndCrossUserGuards:
    @pytest.mark.asyncio
    async def test_refuse_others_turns_single_automation_and_cross_user(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Single-user / automation turn initiated by owner: edit, regenerate, answer card, follow-up all pass.
        from src.server.database import user as user_db

        orig_others = senders.others_turns_from
        orig_latest = senders.latest_turn_sender
        orig_paused = senders.paused_turn_sender
        monkeypatch.setattr(
            senders, "others_turns_from", create_autospec(orig_others, return_value=False)
        )
        monkeypatch.setattr(
            senders, "latest_turn_sender", create_autospec(orig_latest, return_value=OWNER_B)
        )
        monkeypatch.setattr(
            senders, "paused_turn_sender", create_autospec(orig_paused, return_value=OWNER_B)
        )
        await refuse_others_turns(
            THREAD_ID,
            ChatRequest(messages=[], fork_from_turn=0),
            OWNER_B,
            replaced=0,
        )
        await refuse_others_turns(
            THREAD_ID,
            ChatRequest(
                messages=[],
                hitl_response={"i1": HITLResponse(decisions=[HITLDecision(type="approve")])},
            ),
            OWNER_B,
            replaced=None,
        )
        await refuse_others_turns(
            THREAD_ID,
            ChatRequest(messages=[]),
            OWNER_B,
            replaced=None,
        )

        # Cross-user turn: non-sender edit/regenerate -> 403, answer paused card -> 403, waiting new msg -> 409.
        monkeypatch.setattr(
            senders, "others_turns_from", create_autospec(orig_others, return_value=True)
        )
        monkeypatch.setattr(
            senders, "latest_turn_sender", create_autospec(orig_latest, return_value=COLLEAGUE_A)
        )
        monkeypatch.setattr(
            senders, "paused_turn_sender", create_autospec(orig_paused, return_value=COLLEAGUE_A)
        )
        monkeypatch.setattr(
            user_db,
            "names_of",
            create_autospec(user_db.names_of, return_value={COLLEAGUE_A: "Alice"}),
        )

        with pytest.raises(HTTPException) as edit_exc:
            await refuse_others_turns(
                THREAD_ID,
                ChatRequest(messages=[], fork_from_turn=0),
                OWNER_B,
                replaced=0,
            )
        assert edit_exc.value.status_code == 403
        assert edit_exc.value.detail["type"] == "another_members_turn"

        with pytest.raises(HTTPException) as ans_exc:
            await refuse_others_turns(
                THREAD_ID,
                ChatRequest(
                    messages=[],
                    hitl_response={"i1": HITLResponse(decisions=[HITLDecision(type="approve")])},
                ),
                OWNER_B,
                replaced=None,
            )
        assert ans_exc.value.status_code == 403
        assert ans_exc.value.detail["type"] == "another_members_turn"

        with pytest.raises(HTTPException) as wait_exc:
            await refuse_others_turns(
                THREAD_ID,
                ChatRequest(messages=[]),
                OWNER_B,
                replaced=None,
            )
        assert wait_exc.value.status_code == 409
        assert wait_exc.value.detail["code"] == "another_member"

    @pytest.mark.asyncio
    async def test_retry_review_task_single_and_cross_user(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        orig_run = senders.run_sender
        orig_turn = senders.turn_sender
        orig_task = sr_db.get_active_task_run
        monkeypatch.setattr(
            senders, "run_sender", create_autospec(orig_run, return_value=OWNER_B)
        )
        monkeypatch.setattr(
            senders, "turn_sender", create_autospec(orig_turn, return_value=OWNER_B)
        )
        monkeypatch.setattr(
            sr_db,
            "get_active_task_run",
            create_autospec(orig_task, return_value={"user_id": OWNER_B}),
        )
        await refuse_others_retry(RUN_ID, OWNER_B)
        await refuse_others_review(THREAD_ID, 0, OWNER_B)
        await refuse_others_task(THREAD_ID, "t1", OWNER_B)

        # Task steer with NULL user_id (legacy / system row) is allowed.
        monkeypatch.setattr(
            sr_db,
            "get_active_task_run",
            create_autospec(orig_task, return_value={"user_id": None}),
        )
        await refuse_others_task(THREAD_ID, "t1", OWNER_B)

        # Cross-user turns are rejected for non-sender.
        monkeypatch.setattr(
            senders, "run_sender", create_autospec(orig_run, return_value=COLLEAGUE_A)
        )
        monkeypatch.setattr(
            senders, "turn_sender", create_autospec(orig_turn, return_value=COLLEAGUE_A)
        )
        monkeypatch.setattr(
            sr_db,
            "get_active_task_run",
            create_autospec(orig_task, return_value={"user_id": COLLEAGUE_A}),
        )
        with pytest.raises(HTTPException) as exc:
            await refuse_others_retry(RUN_ID, OWNER_B)
        assert exc.value.status_code == 403
        with pytest.raises(HTTPException) as exc:
            await refuse_others_review(THREAD_ID, 0, OWNER_B)
        assert exc.value.status_code == 403
        with pytest.raises(HTTPException) as exc:
            await refuse_others_task(THREAD_ID, "t1", OWNER_B)
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_workspace_owner_can_stop_cross_user_turn_as_member(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.server.app.threads import messaging, router

        app = create_test_app(router)
        app.dependency_overrides[principal_mod._RUN] = lambda: Principal(OWNER_B, "session")
        cancel_mock = create_autospec(
            cancel_dispatch.cancel_workflow, return_value={"cancelled": True}
        )
        monkeypatch.setattr(
            tl_db,
            "get_active_run",
            create_autospec(
                tl_db.get_active_run,
                return_value={
                    "conversation_thread_id": THREAD_ID,
                    "conversation_response_id": RUN_ID,
                    "user_id": COLLEAGUE_A,
                },
            ),
        )
        with (
            patch.object(
                messaging,
                "thread_access",
                create_autospec(
                    messaging.thread_access,
                    return_value=Access(OWNER_B, multi_sender=True),
                ),
            ),
            patch.object(cancel_dispatch, "cancel_workflow", cancel_mock),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                resp = await client.post(f"/api/v1/threads/{THREAD_ID}/cancel")
        assert resp.status_code == 200
        cancel_mock.assert_awaited_once_with(THREAD_ID, RUN_ID, by="member")

    @pytest.mark.asyncio
    async def test_computer_token_cancel_in_personal_workspace_stays_agent(self) -> None:
        from src.server.app.threads import messaging, router

        app = create_test_app(router)
        app.dependency_overrides[principal_mod._RUN] = lambda: Principal(
            OWNER_B, "computer", computer_id="comp-1"
        )
        cancel_mock = create_autospec(
            cancel_dispatch.cancel_workflow, return_value={"cancelled": True}
        )
        stop_mock = create_autospec(messaging.stop_target, return_value=(RUN_ID, "member"))
        with (
            patch.object(
                messaging,
                "thread_access",
                create_autospec(
                    messaging.thread_access,
                    return_value=Access(OWNER_B, multi_sender=True),
                ),
            ),
            patch.object(messaging, "stop_target", stop_mock),
            patch.object(cancel_dispatch, "cancel_workflow", cancel_mock),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                resp = await client.post(f"/api/v1/threads/{THREAD_ID}/cancel?run_id={RUN_ID}")
        assert resp.status_code == 200
        stop_mock.assert_not_awaited()
        cancel_mock.assert_awaited_once_with(THREAD_ID, RUN_ID, by="agent")

    @pytest.mark.asyncio
    async def test_confirmation_card_blocks_owner_on_cross_user_turn(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            dalton_settings,
            "is_dalton_multiuser_auth_enabled",
            create_autospec(dalton_settings.is_dalton_multiuser_auth_enabled, return_value=True),
        )
        monkeypatch.setattr(
            dalton_auth,
            "is_dalton_supabase_auth_enabled",
            create_autospec(dalton_auth.is_dalton_supabase_auth_enabled, return_value=True),
        )
        monkeypatch.setattr(
            access_tiers,
            "classify_owner_tier",
            create_autospec(access_tiers.classify_owner_tier, return_value="internal"),
        )
        orig_latest = senders.latest_turn_sender
        sender_spy = create_autospec(orig_latest, return_value=COLLEAGUE_A)
        monkeypatch.setattr(senders, "latest_turn_sender", sender_spy)

        req = ChatRequest(
            messages=[],
            hitl_response={"iid-1": HITLResponse(decisions=[HITLDecision(type="approve")])},
        )
        thread_meta = {
            "user_id": OWNER_B,
            "workspace_owner_id": OWNER_B,
            "workspace_id": WS_NORMAL,
            "workspace_config": {},
            "workspace_status": "active",
        }
        raw_req = StarletteRequest(
            {"type": "http", "method": "POST", "path": "/", "headers": []}
        )
        pending = {
            "iid-1": {"value": {"action_requests": [{"type": "create_workspace", "args": {}}]}}
        }
        with pytest.raises(HTTPException) as exc:
            await ch._verify_web_confirm_resume(
                thread_id=THREAD_ID,
                request=req,
                newest=SimpleNamespace(checkpoint={"channel_values": {}}),
                pending_by_id=pending,
                guarded_by_id=pending,
                principal=Principal(OWNER_B, "session"),
                raw_request=raw_req,
                thread_meta=thread_meta,
            )
        assert exc.value.status_code == 403
        assert exc.value.detail["code"] == "confirm_initiator_mismatch"
        sender_spy.assert_awaited_once_with(THREAD_ID)

        # Single-user turn passes initiator check (rewritten scope_changed because snapshot absent, not 403).
        owner_spy = create_autospec(orig_latest, return_value=OWNER_B)
        monkeypatch.setattr(senders, "latest_turn_sender", owner_spy)
        res = await ch._verify_web_confirm_resume(
            thread_id=THREAD_ID,
            request=req,
            newest=SimpleNamespace(checkpoint={"channel_values": {}}),
            pending_by_id=pending,
            guarded_by_id=pending,
            principal=Principal(OWNER_B, "session"),
            raw_request=raw_req,
            thread_meta=thread_meta,
        )
        assert res is not None
        owner_spy.assert_awaited_once_with(THREAD_ID)

    @pytest.mark.asyncio
    async def test_channel_button_confirm_cross_user_rejected_and_single_user_allowed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            dalton_settings,
            "is_dalton_multiuser_auth_enabled",
            create_autospec(dalton_settings.is_dalton_multiuser_auth_enabled, return_value=True),
        )
        monkeypatch.setattr(
            access_tiers,
            "classify_owner_tier",
            create_autospec(access_tiers.classify_owner_tier, return_value="internal"),
        )
        orig_latest = senders.latest_turn_sender
        cross_spy = create_autospec(orig_latest, return_value=COLLEAGUE_A)
        monkeypatch.setattr(senders, "latest_turn_sender", cross_spy)

        claim_ctx = {
            "thread_id": THREAD_ID,
            "request_key": REQ_KEY,
            "settled_via": "channel_button",
            "platform": "feishu",
            "interrupt_id": "iid-1",
            "settled_by_user_id": OWNER_B,
        }
        req = ChatRequest(
            messages=[],
            request_key=REQ_KEY,
            hitl_response={"iid-1": HITLResponse(decisions=[HITLDecision(type="approve")])},
        )
        pending = {
            "iid-1": {"value": {"action_requests": [{"type": "create_workspace", "args": {}}]}}
        }
        raw_req = StarletteRequest(
            {
                "type": "http",
                "method": "POST",
                "path": "/",
                "headers": [(b"x-channel-resume-claim-id", b"claim-1")],
            }
        )
        raw_req.state.dalton_channel_resume_claim = claim_ctx
        thread_meta = {
            "user_id": OWNER_B,
            "workspace_owner_id": OWNER_B,
            "workspace_id": WS_NORMAL,
            "workspace_config": {},
            "workspace_status": "active",
        }
        with pytest.raises(HTTPException) as exc:
            await cat.verify_channel_button_confirm_resume(
                thread_id=THREAD_ID,
                request=req,
                newest=SimpleNamespace(checkpoint={"channel_values": {}}),
                pending_by_id=pending,
                guarded_by_id=pending,
                principal=Principal(OWNER_B, "session"),
                raw_request=raw_req,
                thread_meta=thread_meta,
            )
        assert exc.value.status_code == 409
        cross_spy.assert_awaited_once_with(THREAD_ID)

        # Single-user turn passes initiator check (returns verified=True).
        monkeypatch.setattr(
            cat,
            "is_verified_managed_cloud_create_workspace",
            create_autospec(cat.is_verified_managed_cloud_create_workspace, return_value=True),
        )
        owner_spy = create_autospec(orig_latest, return_value=OWNER_B)
        monkeypatch.setattr(senders, "latest_turn_sender", owner_spy)
        verified, _ = await cat.verify_channel_button_confirm_resume(
            thread_id=THREAD_ID,
            request=req,
            newest=SimpleNamespace(checkpoint={"channel_values": {}}),
            pending_by_id=pending,
            guarded_by_id=pending,
            principal=Principal(OWNER_B, "session"),
            raw_request=raw_req,
            thread_meta=thread_meta,
        )
        assert verified is True
        owner_spy.assert_awaited_once_with(THREAD_ID)

    @pytest.mark.asyncio
    async def test_replay_names_turn_senders_only_when_not_shared_link(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            dalton_settings,
            "is_dalton_multiuser_auth_enabled",
            create_autospec(dalton_settings.is_dalton_multiuser_auth_enabled, return_value=True),
        )
        monkeypatch.setattr(
            access_tiers,
            "classify_owner_tier",
            create_autospec(access_tiers.classify_owner_tier, return_value="internal"),
        )
        rows = ThreadRows(
            thread_id=THREAD_ID,
            owner_id=OWNER_B,
            workspace_owner_id=OWNER_B,
            thread={
                "workspace_id": WS_NORMAL,
                "workspace_status": "active",
                "workspace_config": {},
            },
            queries=[],
            responses_by_turn={},
            usages=[],
            provenance=[],
            run_facts=[],
        )
        user_line = line_of({"event": "user_message", "data": {"turn_index": 0, "content": "hi"}})
        page = ThreadPage(
            parts=[PagePart(THREAD_ID, OWNER_B, [user_line], rows=rows)],
            first_turn_index=0,
            has_more=False,
            source="checkpoint",
        )
        name_mock = create_autospec(shared_viewer.name_turn_senders, return_value=None)
        with (
            patch.object(
                replay_pages,
                "finish_lines",
                create_autospec(replay_pages.finish_lines, return_value=None),
            ),
            patch.object(
                sharing_hooks,
                "thread_has_other_senders",
                create_autospec(sharing_hooks.thread_has_other_senders, return_value=True),
            ),
            patch.object(shared_viewer, "name_turn_senders", name_mock),
        ):
            await page.finish(for_share=True)
            name_mock.assert_not_awaited()
            await page.finish(for_share=False)
            name_mock.assert_awaited_once_with(THREAD_ID, [user_line])

    @pytest.mark.asyncio
    async def test_stop_target_returns_user_for_single_user_and_member_for_cross_user(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        orig_get_run = tl_db.get_run
        monkeypatch.setattr(
            tl_db,
            "get_run",
            create_autospec(
                orig_get_run,
                return_value={
                    "conversation_thread_id": THREAD_ID,
                    "conversation_response_id": RUN_ID,
                    "user_id": OWNER_B,
                },
            ),
        )
        assert await stop_target(THREAD_ID, RUN_ID, OWNER_B) == (RUN_ID, "user")

        monkeypatch.setattr(
            tl_db,
            "get_run",
            create_autospec(
                orig_get_run,
                return_value={
                    "conversation_thread_id": THREAD_ID,
                    "conversation_response_id": RUN_ID,
                    "user_id": COLLEAGUE_A,
                },
            ),
        )
        assert await stop_target(THREAD_ID, RUN_ID, OWNER_B) == (RUN_ID, "member")

        monkeypatch.setattr(
            tl_db, "get_run", create_autospec(orig_get_run, return_value=None)
        )
        assert await stop_target(THREAD_ID, RUN_ID, OWNER_B) == (RUN_ID, "user")

    @pytest.mark.asyncio
    async def test_replay_sender_skips_null_sender(self) -> None:
        with patch.object(
            shared_viewer,
            "turn_senders",
            create_autospec(shared_viewer.turn_senders, return_value={}),
        ):
            line = line_of({"event": "user_message", "data": {"turn_index": 0, "content": "sys"}})
            await shared_viewer.name_turn_senders(THREAD_ID, [line])
            assert "sender" not in json.loads(line.data_json)
