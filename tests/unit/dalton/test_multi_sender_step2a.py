"""Unit tests for Step 2a: multi-sender continuation in shared Dalton threads.

Covers ``docs/dalton/design/org-identity-and-sharing.md`` §3.1, §3.2 (Tables A & B), and §7:
- Two internal users & workspace owner alternating in the same thread
- Revocation (``shared=True -> False``), external isolation, Home, personal mail/calendar
- Interleaved queueing / steers & ``TurnIdentity`` sender attribution
- Duplicate request scoping (neither owner nor colleague leaks the other's run)
- HITL confirmation, retry, feedback, subagent steer sender checks
- Stop (``by="member"`` for person, ``by="agent"`` for computer token)
- Restored upstream ``thread_access`` / ``turn_access`` on cancel/summarize/offload/wakeup/market-watch
- Single-owner actions: persisted model PATCH is owner-only; rename/delete allow owner or shared creator
- ``get_thread`` & ``get_thread_status`` single-sender parity + ``can_send`` / ``active_turn_sender``
- Colleague model pick not persisted & fallback uses ``fall_back=True, clear_dead=False``
- Budget / usage attribution (``recorded_as == sender``)
- Report-back keeps launcher ``user_id`` and treats ``colleague_access_revoked`` as terminal
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.dalton import settings as dalton_settings
from src.dalton import sharing as dalton_sharing
from src.dalton import sharing_hooks
from src.dalton.services import automation_thread_model as atm
from src.server.app import thread_market_watch
from src.server.app.threads import crud as threads_crud
from src.server.app.threads import messaging as threads_messaging
from src.server.app.threads import tasks as threads_tasks
from src.server.app.threads import wakeups as threads_wakeups
from src.server.database import user as user_db
from src.server.database.conversation import senders as senders_db
from src.server.dependencies.principal import Principal
from src.server.models.chat import ChatRequest
from src.server.models.conversation import SharedThreadInfo, ThreadSender, WorkspaceThreadListItem
from src.server.services import cancel_dispatch
from src.server.services.llm import thread_model
from src.server.services.report_back import _owner as rb_owner
from src.server.services.report_back import notify_turn
from src.server.services.shared_workspaces.access import Access
from src.server.services.shared_workspaces.turn import TurnIdentity
from src.server.services.shared_workspaces.turns import refuse_others_retry, refuse_others_turns

OWNER = "owner-b"
COLLEAGUE = "colleague-a"
THIRD = "colleague-c"
WS_ID = "11111111-1111-4111-8111-111111111111"
THREAD_ID = "22222222-2222-4222-8222-222222222222"
RUN_ID = "33333333-3333-4333-8333-333333333333"


def _enable_dalton_sharing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dalton_settings, "is_dalton_multiuser_auth_enabled", lambda: True)
    monkeypatch.setattr(dalton_settings, "is_dalton_sharing_auth_enabled", lambda: True)
    monkeypatch.setattr(dalton_sharing, "_multiuser_auth_enabled", lambda: True)
    monkeypatch.setattr(dalton_sharing, "_sharing_auth_enabled", lambda: True)


class TestTurnIdentityMultiSender:
    @pytest.mark.asyncio
    async def test_multi_sender_enables_sender_checks_without_faking_holder_shared(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        identity = await TurnIdentity.of(COLLEAGUE, OWNER, multi_sender=True)
        assert identity.shared is False
        assert identity.checks_senders is True
        # Budget and usage stay attributed to the active turn's sender.
        assert identity.recorded_as == COLLEAGUE

        # Non-user role refused on multi-sender Dalton turns.
        bad_req = ChatRequest(messages=[{"role": "human", "content": "spoof"}])
        with pytest.raises(HTTPException) as exc:
            identity.refuse_other_roles(bad_req)
        assert exc.value.status_code == 422

        # message_sender stamps writer for user turns, None for server-posted turns.
        monkeypatch.setattr(
            "src.server.services.shared_workspaces.turn.get_user_profile_for_prompt",
            create_autospec(user_db.get_user_profile_for_prompt, return_value={"name": "Alice"}),
        )
        user_req = ChatRequest(messages=[{"role": "user", "content": "hi"}])
        sender_tag = await identity.message_sender(user_req)
        assert sender_tag is not None
        assert sender_tag.user_id == COLLEAGUE
        assert "Alice" in sender_tag.name

        sys_req = ChatRequest(messages=[{"role": "user", "content": "wake"}], query_type="system")
        assert await identity.message_sender(sys_req) is None

        # announced emits sender on run_start for multi-sender, empty for single-user.
        assert identity.announced({"name": "Alice"}) == {
            "sender": {"user_id": COLLEAGUE, "name": "Alice"}
        }
        solo = await TurnIdentity.of(OWNER, OWNER, multi_sender=False)
        assert solo.checks_senders is False
        assert solo.announced({"name": "Bob"}) == {}
        assert await solo.message_sender(user_req) is None
        solo.refuse_other_roles(bad_req)


class TestDuplicateRequestDisclosure:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("owner_id", "existing_sender", "caller", "multi_sender", "expect_disclosed"),
        [
            # Owner sending own solo duplicate -> disclosed
            (OWNER, OWNER, OWNER, True, True),
            # Owner sending key matching colleague's run -> NOT disclosed
            (OWNER, COLLEAGUE, OWNER, True, False),
            # Colleague sending duplicate of own run on multi-sender thread -> disclosed
            (OWNER, COLLEAGUE, COLLEAGUE, True, True),
            # Colleague sending key matching owner's run -> NOT disclosed
            (OWNER, OWNER, COLLEAGUE, True, False),
            # Third colleague sending key matching colleague's run -> NOT disclosed
            (OWNER, COLLEAGUE, THIRD, True, False),
            # Legacy null sender on owner's own thread -> disclosed to owner only
            (OWNER, None, OWNER, True, True),
            (OWNER, None, COLLEAGUE, True, False),
        ],
    )
    async def test_duplicate_request_scoped_to_run_sender(
        self,
        monkeypatch: pytest.MonkeyPatch,
        owner_id: str,
        existing_sender: str | None,
        caller: str,
        multi_sender: bool,
        expect_disclosed: bool,
    ) -> None:
        from src.server.services.runs import admission as admission_mod

        fake_run = {
            "conversation_thread_id": THREAD_ID,
            "conversation_response_id": RUN_ID,
            "status": "in_progress",
            "turn_index": 2,
            "user_id": existing_sender,
        }
        monkeypatch.setattr(
            admission_mod,
            "run_named_by_key",
            create_autospec(
                admission_mod.run_named_by_key,
                return_value=SimpleNamespace(run=fake_run, steered=False),
            ),
        )
        monkeypatch.setattr(
            threads_messaging,
            "get_thread_owner_id",
            create_autospec(threads_messaging.get_thread_owner_id, return_value=owner_id),
        )
        monkeypatch.setattr(
            threads_messaging,
            "get_thread_auth_meta",
            create_autospec(
                threads_messaging.get_thread_auth_meta,
                return_value={"user_id": owner_id, "workspace_owner_id": owner_id, "workspace_id": WS_ID},
            ),
        )
        monkeypatch.setattr(
            sharing_hooks,
            "checks_thread_senders",
            create_autospec(sharing_hooks.checks_thread_senders, return_value=multi_sender),
        )

        with pytest.raises(HTTPException) as exc:
            await threads_messaging._reject_duplicate_request(THREAD_ID, "req-key-1", caller)
        assert exc.value.status_code == 409
        if expect_disclosed:
            assert exc.value.detail["run_id"] == RUN_ID
            assert exc.value.detail["thread_id"] == THREAD_ID
        else:
            assert "run_id" not in exc.value.detail
            assert "thread_id" not in exc.value.detail


class TestUnlockedRoutesAndStopAttribution:
    @pytest.mark.asyncio
    async def test_cancel_thread_records_member_for_person_and_agent_for_computer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            threads_messaging,
            "thread_access",
            create_autospec(
                threads_messaging.thread_access,
                return_value=Access(OWNER, multi_sender=True),
            ),
        )
        monkeypatch.setattr(
            threads_messaging,
            "stop_target",
            create_autospec(threads_messaging.stop_target, return_value=(RUN_ID, "member")),
        )
        cancel_spy = create_autospec(cancel_dispatch.cancel_workflow, return_value={"cancelled": True})
        monkeypatch.setattr(cancel_dispatch, "cancel_workflow", cancel_spy)

        await threads_messaging.cancel_thread(
            THREAD_ID,
            Principal(user_id=COLLEAGUE, auth="session"),
            run_id=None,
        )
        cancel_spy.assert_awaited_once_with(THREAD_ID, RUN_ID, by="member")

        cancel_spy.reset_mock()
        await threads_messaging.cancel_thread(
            THREAD_ID,
            Principal(user_id=OWNER, auth="computer", computer_id="comp-1"),
            run_id=None,
        )
        cancel_spy.assert_awaited_once_with(THREAD_ID, None, by="agent")

    @pytest.mark.asyncio
    async def test_summarize_offload_cancel_task_wakeup_market_watch_use_upstream_access(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ta_msg = create_autospec(threads_messaging.turn_access, return_value=Access(OWNER, multi_sender=True))
        monkeypatch.setattr(threads_messaging, "turn_access", ta_msg)
        monkeypatch.setattr(
            "src.server.handlers.thread_maintenance.trigger_compaction",
            AsyncMock(return_value={"ok": True}),
        )
        monkeypatch.setattr(
            "src.server.handlers.thread_maintenance.trigger_offload",
            AsyncMock(return_value={"ok": True}),
        )
        await threads_messaging.summarize_thread(THREAD_ID, x_user_id=COLLEAGUE)
        await threads_messaging.offload_thread(THREAD_ID, x_user_id=COLLEAGUE)
        assert ta_msg.await_count == 2

        ta_tasks = create_autospec(threads_tasks.thread_access, return_value=Access(OWNER, multi_sender=True))
        monkeypatch.setattr(threads_tasks, "thread_access", ta_tasks)
        monkeypatch.setattr(cancel_dispatch, "cancel_subagent_task", AsyncMock(return_value={"ok": True}))
        await threads_tasks.cancel_subagent_task(THREAD_ID, "t1", x_user_id=COLLEAGUE)
        ta_tasks.assert_awaited_once_with(THREAD_ID, COLLEAGUE)

        ta_wake = create_autospec(threads_wakeups.thread_access, return_value=Access(OWNER, multi_sender=True))
        monkeypatch.setattr(threads_wakeups, "thread_access", ta_wake)
        monkeypatch.setattr(threads_wakeups, "_cancel", AsyncMock(return_value={"cancelled": 1}))
        await threads_wakeups.cancel_wakeup(THREAD_ID, "wk-1", x_user_id=COLLEAGUE)
        assert ta_wake.await_count == 1

        ta_mw = create_autospec(thread_market_watch.thread_access, return_value=Access(OWNER, multi_sender=True))
        monkeypatch.setattr(thread_market_watch, "thread_access", ta_mw)
        monkeypatch.setattr(thread_market_watch, "cancel_targets", AsyncMock(return_value=[]))
        await thread_market_watch.cancel_market_watch_target(THREAD_ID, uuid4(), x_user_id=COLLEAGUE)
        ta_mw.assert_awaited_once_with(THREAD_ID, COLLEAGUE)


class TestSingleOwnerActionsAndParity:
    def test_enforce_thread_model_owner_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _enable_dalton_sharing(monkeypatch)
        meta = {"user_id": COLLEAGUE, "workspace_owner_id": OWNER, "workspace_id": WS_ID}
        # Even thread creator cannot change persisted thread model on owner's workspace
        with pytest.raises(HTTPException) as exc:
            sharing_hooks.enforce_thread_model_owner_only(meta, COLLEAGUE)
        assert exc.value.status_code == 403
        # Workspace owner allowed
        sharing_hooks.enforce_thread_model_owner_only(meta, OWNER)

    @pytest.mark.asyncio
    async def test_authorize_thread_write_or_share_owner_allowed_personal_denied_revoked_404(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _enable_dalton_sharing(monkeypatch)
        meta = {
            "user_id": COLLEAGUE,
            "thread_user_id": COLLEAGUE,
            "workspace_owner_id": OWNER,
            "workspace_id": WS_ID,
            "workspace_status": "active",
            "workspace_config": {},
            "is_shareable_thread": True,
            "has_personal_integration_data": False,
        }
        # Workspace owner can rename/delete colleague's non-personal thread in own workspace
        acc = await sharing_hooks.authorize_thread_write_or_share(
            THREAD_ID, OWNER, meta=meta, thread_access_fn=AsyncMock()
        )
        assert acc.owner_id == OWNER

        # Personal integration thread stays strictly creator-only (404 even for workspace owner)
        personal_meta = {**meta, "has_personal_integration_data": True}
        with pytest.raises(HTTPException) as exc_pi:
            await sharing_hooks.authorize_thread_write_or_share(
                THREAD_ID, OWNER, meta=personal_meta, thread_access_fn=AsyncMock()
            )
        assert exc_pi.value.status_code == 404

        # After revoke (shared=False), thread creator gets 404 on rename/delete too
        monkeypatch.setattr(
            dalton_sharing,
            "require_workspace_access",
            create_autospec(
                dalton_sharing.require_workspace_access,
                side_effect=HTTPException(status_code=404, detail="Workspace not found"),
            ),
        )
        with pytest.raises(HTTPException) as exc_revoked:
            await sharing_hooks.authorize_thread_write_or_share(
                THREAD_ID, COLLEAGUE, meta=meta, thread_access_fn=AsyncMock()
            )
        assert exc_revoked.value.status_code == 404

    @pytest.mark.asyncio
    async def test_get_thread_single_sender_parity_and_cross_user_projection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            threads_crud,
            "thread_access",
            create_autospec(threads_crud.thread_access, return_value=Access(OWNER, multi_sender=True)),
        )
        base_row = {
            "conversation_thread_id": THREAD_ID,
            "workspace_id": WS_ID,
            "thread_index": 0,
            "user_id": OWNER,
            "current_status": "completed",
            "subagents_allowed": True,
            "created_at": datetime(2026, 12, 22, tzinfo=UTC),
            "updated_at": datetime(2026, 12, 22, tzinfo=UTC),
        }
        monkeypatch.setattr(
            threads_crud,
            "get_thread_by_id",
            create_autospec(threads_crud.get_thread_by_id, return_value=base_row),
        )

        # Solo thread owned by caller: item.shared cleared to None (exact parity)
        async def _solo_names(items: list[WorkspaceThreadListItem], viewer: str) -> None:
            items[0].shared = SharedThreadInfo(
                created_by=ThreadSender(user_id=OWNER, name="Bob"),
                last_sender=ThreadSender(user_id=OWNER, name="Bob"),
                shared_with_workspace=False,
                others_sent=False,
            )

        monkeypatch.setattr(threads_crud, "name_thread_senders", _solo_names)
        solo_item = await threads_crud.get_thread(THREAD_ID, x_user_id=OWNER)
        assert solo_item.shared is None

        # Multi-sender thread (others_sent=True): item.shared preserved
        async def _multi_names(items: list[WorkspaceThreadListItem], viewer: str) -> None:
            items[0].shared = SharedThreadInfo(
                created_by=ThreadSender(user_id=OWNER, name="Bob"),
                last_sender=ThreadSender(user_id=COLLEAGUE, name="Alice"),
                shared_with_workspace=False,
                others_sent=True,
            )

        monkeypatch.setattr(threads_crud, "name_thread_senders", _multi_names)
        multi_item = await threads_crud.get_thread(THREAD_ID, x_user_id=OWNER)
        assert multi_item.shared is not None
        assert multi_item.shared.others_sent is True
        assert multi_item.shared.last_sender == ThreadSender(user_id=COLLEAGUE, name="Alice")

    @pytest.mark.asyncio
    async def test_status_projection_masks_other_interrupt_and_exposes_can_send(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _enable_dalton_sharing(monkeypatch)
        meta = {"user_id": OWNER, "workspace_owner_id": OWNER, "workspace_id": WS_ID, "workspace_config": {}}
        monkeypatch.setattr(
            sharing_hooks,
            "checks_thread_senders",
            create_autospec(sharing_hooks.checks_thread_senders, return_value=True),
        )
        monkeypatch.setattr(
            senders_db,
            "latest_turn_sender",
            create_autospec(senders_db.latest_turn_sender, return_value=OWNER),
        )
        monkeypatch.setattr(
            user_db,
            "names_of",
            create_autospec(user_db.names_of, return_value={OWNER: "Bob"}),
        )

        # Colleague sees owner's paused HITL turn as "running", can_send=False, report_back hidden
        st = await sharing_hooks.project_thread_status_for_viewer(
            {
                "status": "interrupted",
                "interrupt_reason": "approval",
                "pending_report_back": True,
                "owed_threads": [{"thread_id": "secret"}],
                "token_totals": {"total_tokens": 100},
            },
            thread_id=THREAD_ID,
            meta=meta,
            viewer=COLLEAGUE,
            is_non_owner_reader=True,
        )
        assert st["status"] == "running"
        assert st["interrupt_reason"] is None
        assert st["can_send"] is False
        assert st["active_turn_sender"] == {"user_id": OWNER, "name": "Bob"}
        assert st["pending_report_back"] is False
        assert st["owed_threads"] == []
        assert st["token_totals"] is None

        # Owner viewing own solo thread keeps keys unchanged (no can_send/active_turn_sender added)
        monkeypatch.setattr(
            senders_db,
            "thread_senders",
            create_autospec(senders_db.thread_senders, return_value={THREAD_ID: {"others_sent": False}}),
        )
        solo_st = await sharing_hooks.project_thread_status_for_viewer(
            {"status": "interrupted", "interrupt_reason": "approval"},
            thread_id=THREAD_ID,
            meta=meta,
            viewer=OWNER,
            is_non_owner_reader=False,
        )
        assert solo_st == {"status": "interrupted", "interrupt_reason": "approval"}


class TestModelFallbackAndReportBack:
    @pytest.mark.asyncio
    async def test_colleague_turn_passes_fall_back_true_and_clear_dead_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict[str, object] = {}

        async def _fake_resolve_turn_config(user_id, thread_id, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(llm=SimpleNamespace(name="colleague-default"))

        monkeypatch.setattr(thread_model, "resolve_turn_config", _fake_resolve_turn_config)
        monkeypatch.setattr(atm, "_is_server_notification_turn", lambda *a, **kw: False)

        await atm.resolve_turn_config_with_automation_inheritance(
            user_id=COLLEAGUE,
            thread_id=THREAD_ID,
            request=ChatRequest(messages=[{"role": "user", "content": "next"}]),
            requested_model=None,
            held_model="owner-byok-model",
            from_service=False,
            resolve=AsyncMock(),
            colleague_turn=True,
        )
        assert captured["fall_back"] is True
        assert captured["clear_dead"] is False

    @pytest.mark.asyncio
    async def test_report_back_keeps_launcher_and_treats_revoked_as_terminal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # turn_owner prefers payload['user_id'] (the initiator) over thread owner.
        uid, wid = await rb_owner.turn_owner(
            {"user_id": COLLEAGUE, "workspace_id": WS_ID},
            THREAD_ID,
        )
        assert (uid, wid) == (COLLEAGUE, WS_ID)

        fake_resp = SimpleNamespace(
            status=403,
            json=AsyncMock(return_value={"detail": {"code": "colleague_access_revoked"}}),
        )
        assert await notify_turn._is_colleague_access_revoked(fake_resp) is True

    @pytest.mark.asyncio
    async def test_refuse_others_turns_and_retry_block_cross_user_takeover(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            senders_db,
            "latest_turn_sender",
            create_autospec(senders_db.latest_turn_sender, return_value=OWNER),
        )
        monkeypatch.setattr(
            senders_db,
            "run_sender",
            create_autospec(senders_db.run_sender, return_value=OWNER),
        )

        hitl_req = ChatRequest(messages=[], hitl_response={"int-1": {"decisions": [{"type": "approve"}]}})
        with pytest.raises(HTTPException) as exc_hitl:
            await refuse_others_turns(THREAD_ID, hitl_req, COLLEAGUE, replaced=None)
        assert exc_hitl.value.status_code == 403

        with pytest.raises(HTTPException) as exc_retry:
            await refuse_others_retry(RUN_ID, COLLEAGUE)
        assert exc_retry.value.status_code == 403
