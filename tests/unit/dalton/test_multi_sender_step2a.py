"""Unit tests for Step 2a: multi-sender continuation in shared Dalton threads.

Covers ``docs/dalton/design/org-identity-and-sharing.md`` §3.1, §3.2 (Tables A & B), and §7:
- Single-sender parity: solo Dalton thread keeps identical roles, sender tags, status, and detail fields
- True multi-sender (``has_other_senders``): enables ``refuse_other_roles``, ``message_sender``, ``announced``
- ``checks_senders`` stays active even on solo turns (protects ``wait_or_steer`` and duplicate checks)
- Post-graph restart resume preserves ``run_user_id`` (not workspace owner)
- Duplicate request disclosure shared helper across HTTP, SSE, and dispatch
- Revocation (``shared=True -> False``), private side-chat 404 even for owner rename/delete
- ``cancel_subagent_task`` scopes ``returned_steers`` to caller on multi-sender threads
- ``/status`` clears ``owed_report_kinds`` for non-owner readers
- ``_compaction_config`` forces ``clear_dead=False`` for non-owner
- Colleague model pick not persisted & fallback uses ``fall_back=True, clear_dead=False``
- Report-back keeps launcher ``user_id`` and treats ``colleague_access_revoked`` as terminal
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import create_autospec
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
from src.server.contracts.status import RESTART_INTERRUPTED_META
from src.server.database import conversation as conv_db
from src.server.database import user as user_db
from src.server.database.conversation import senders as senders_db
from src.server.database.runs import restart_resume as rr_db
from src.server.dependencies.principal import Principal
from src.server.handlers import thread_maintenance
from src.server.models.chat import ChatRequest
from src.server.models.conversation import SharedThreadInfo, ThreadSender, WorkspaceThreadListItem
from src.server.services import cancel_dispatch
from src.server.services.llm import thread_model
from src.server.services.report_back import _owner as rb_owner
from src.server.services.report_back import notify_turn
from src.server.services.report_back import restart as restart_mod
from src.server.services.shared_workspaces import access as sw_access
from src.server.services.shared_workspaces.access import Access
from src.server.services.shared_workspaces.turn import TurnIdentity
from src.server.services.shared_workspaces.turns import refuse_others_retry, refuse_others_turns
from tests.unit.server.thread_rows import thread_row

OWNER = "owner-b"
COLLEAGUE = "colleague-a"
THIRD = "colleague-c"
WS_ID = "11111111-1111-4111-8111-111111111111"
THREAD_ID = "22222222-2222-4222-8222-222222222222"
RUN_ID = "33333333-3333-4333-8333-333333333333"


def _enable_dalton_sharing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_multiuser_auth_enabled",
        create_autospec(dalton_settings.is_dalton_multiuser_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_sharing_auth_enabled",
        create_autospec(dalton_settings.is_dalton_sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "_multiuser_auth_enabled",
        create_autospec(dalton_sharing._multiuser_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "_sharing_auth_enabled",
        create_autospec(dalton_sharing._sharing_auth_enabled, return_value=True),
    )


class TestTurnIdentityMultiSender:
    @pytest.mark.asyncio
    async def test_solo_dalton_thread_preserves_dalton_main_protocol(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Internal member solo thread: checks_senders=True (guards wait_or_steer),
        # has_other_senders=False (names_senders=False -> exact dalton/main behavior).
        solo = await TurnIdentity.of(OWNER, OWNER, multi_sender=True, has_other_senders=False)
        assert solo.shared is False
        assert solo.checks_senders is True
        assert solo.names_senders is False

        human_req = ChatRequest(messages=[{"role": "human", "content": "hi"}])
        solo.refuse_other_roles(human_req)  # must NOT 422 on solo thread
        assert await solo.message_sender(human_req) is None
        assert solo.announced({"name": "Bob"}) == {}

    @pytest.mark.asyncio
    async def test_multi_sender_enables_sender_checks_without_faking_holder_shared(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        identity = await TurnIdentity.of(
            COLLEAGUE, OWNER, multi_sender=True, has_other_senders=True
        )
        assert identity.shared is False
        assert identity.checks_senders is True
        assert identity.names_senders is True
        assert identity.recorded_as == COLLEAGUE

        bad_req = ChatRequest(messages=[{"role": "human", "content": "spoof"}])
        with pytest.raises(HTTPException) as exc:
            identity.refuse_other_roles(bad_req)
        assert exc.value.status_code == 422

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

        assert identity.announced({"name": "Alice"}) == {
            "sender": {"user_id": COLLEAGUE, "name": "Alice"}
        }


class TestDuplicateRequestDisclosure:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("owner_id", "existing_sender", "caller", "expect_disclosed"),
        [
            (OWNER, OWNER, OWNER, True),
            (OWNER, COLLEAGUE, OWNER, False),
            (OWNER, COLLEAGUE, COLLEAGUE, True),
            (OWNER, OWNER, COLLEAGUE, False),
            (OWNER, COLLEAGUE, THIRD, False),
            (OWNER, None, OWNER, True),
            (OWNER, None, COLLEAGUE, False),
        ],
    )
    async def test_duplicate_request_scoped_to_run_sender(
        self,
        monkeypatch: pytest.MonkeyPatch,
        owner_id: str,
        existing_sender: str | None,
        caller: str,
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
        _enable_dalton_sharing(monkeypatch)
        monkeypatch.setattr(
            dalton_sharing,
            "require_thread_access",
            create_autospec(dalton_sharing.require_thread_access, return_value=owner_id),
        )

        # Shared helper and HTTP probe must agree on every case.
        assert (
            await sharing_hooks.should_disclose_duplicate_run(
                fake_run, caller, get_owner_fn=threads_messaging.get_thread_owner_id
            )
            is expect_disclosed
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
            thread_maintenance,
            "trigger_compaction",
            create_autospec(thread_maintenance.trigger_compaction, return_value={"ok": True}),
        )
        monkeypatch.setattr(
            thread_maintenance,
            "trigger_offload",
            create_autospec(thread_maintenance.trigger_offload, return_value={"ok": True}),
        )
        await threads_messaging.summarize_thread(THREAD_ID, x_user_id=COLLEAGUE)
        await threads_messaging.offload_thread(THREAD_ID, x_user_id=COLLEAGUE)
        assert ta_msg.await_count == 2

        ta_tasks = create_autospec(threads_tasks.thread_access, return_value=Access(OWNER, multi_sender=True))
        monkeypatch.setattr(threads_tasks, "thread_access", ta_tasks)
        cancel_task_spy = create_autospec(cancel_dispatch.cancel_subagent_task, return_value={"ok": True})
        monkeypatch.setattr(cancel_dispatch, "cancel_subagent_task", cancel_task_spy)
        await threads_tasks.cancel_subagent_task(THREAD_ID, "t1", x_user_id=COLLEAGUE)
        ta_tasks.assert_awaited_once_with(THREAD_ID, COLLEAGUE)
        cancel_task_spy.assert_awaited_once_with(THREAD_ID, "t1", caller_user_id=COLLEAGUE)

        ta_wake = create_autospec(threads_wakeups.thread_access, return_value=Access(OWNER, multi_sender=True))
        monkeypatch.setattr(threads_wakeups, "thread_access", ta_wake)
        monkeypatch.setattr(
            threads_wakeups,
            "_cancel",
            create_autospec(threads_wakeups._cancel, return_value={"cancelled": 1}),
        )
        await threads_wakeups.cancel_wakeup(THREAD_ID, "wk-1", x_user_id=COLLEAGUE)
        assert ta_wake.await_count == 1

        ta_mw = create_autospec(thread_market_watch.thread_access, return_value=Access(OWNER, multi_sender=True))
        monkeypatch.setattr(thread_market_watch, "thread_access", ta_mw)
        monkeypatch.setattr(
            thread_market_watch,
            "cancel_targets",
            create_autospec(thread_market_watch.cancel_targets, return_value=[]),
        )
        await thread_market_watch.cancel_market_watch_target(THREAD_ID, uuid4(), x_user_id=COLLEAGUE)
        ta_mw.assert_awaited_once_with(THREAD_ID, COLLEAGUE)


class TestSingleOwnerActionsAndParity:
    def test_enforce_thread_model_owner_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _enable_dalton_sharing(monkeypatch)
        meta = {"user_id": COLLEAGUE, "workspace_owner_id": OWNER, "workspace_id": WS_ID}
        with pytest.raises(HTTPException) as exc:
            sharing_hooks.enforce_thread_model_owner_only(meta, COLLEAGUE)
        assert exc.value.status_code == 403
        sharing_hooks.enforce_thread_model_owner_only(meta, OWNER)

    @pytest.mark.asyncio
    async def test_authorize_thread_write_or_share_runs_thread_access_first(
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
        ta_ok = create_autospec(sw_access.thread_access, return_value=Access(OWNER, multi_sender=True))
        acc = await sharing_hooks.authorize_thread_write_or_share(
            THREAD_ID, OWNER, meta=meta, thread_access_fn=ta_ok
        )
        assert acc.owner_id == OWNER
        ta_ok.assert_awaited_once_with(THREAD_ID, OWNER, meta=meta)

        # Private side-chat (or personal-integration / revoked) denied 404 by thread_access_fn FIRST
        ta_404 = create_autospec(
            sw_access.thread_access,
            side_effect=HTTPException(status_code=404, detail="Thread not found"),
        )
        for actor in (OWNER, COLLEAGUE):
            with pytest.raises(HTTPException) as exc_404:
                await sharing_hooks.authorize_thread_write_or_share(
                    THREAD_ID, actor, meta={**meta, "is_shareable_thread": False}, thread_access_fn=ta_404
                )
            assert exc_404.value.status_code == 404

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
        monkeypatch.setattr(
            threads_crud,
            "get_thread_auth_meta",
            create_autospec(threads_crud.get_thread_auth_meta, return_value=thread_row(user_id=OWNER, workspace_id=WS_ID)),
        )
        other_spy = create_autospec(sharing_hooks.thread_has_other_senders, return_value=False)
        monkeypatch.setattr(sharing_hooks, "thread_has_other_senders", other_spy)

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

        other_spy.return_value = True

        async def _multi_names(items: list[WorkspaceThreadListItem], viewer: str) -> None:
            items[0].shared = SharedThreadInfo(
                created_by=ThreadSender(user_id=OWNER, name="Bob"),
                last_sender=ThreadSender(user_id=COLLEAGUE, name="Alice"),
                shared_with_workspace=False,
                others_sent=False,
            )

        monkeypatch.setattr(threads_crud, "name_thread_senders", _multi_names)
        multi_item = await threads_crud.get_thread(THREAD_ID, x_user_id=OWNER)
        assert multi_item.shared is not None
        assert multi_item.shared.others_sent is True
        assert multi_item.shared.last_sender == ThreadSender(user_id=COLLEAGUE, name="Alice")

    @pytest.mark.asyncio
    async def test_status_projection_masks_interrupt_clears_owed_kinds_and_keeps_solo_parity(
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

        st = await sharing_hooks.project_thread_status_for_viewer(
            {
                "status": "interrupted",
                "interrupt_reason": "approval",
                "pending_report_back": True,
                "owed_threads": [{"thread_id": "secret"}],
                "owed_report_kinds": ["analyst"],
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
        assert st["owed_report_kinds"] == []
        assert st["token_totals"] is None

        # A member's pause leaves the workspace's owner able to send; their running turn does not.
        senders_db.latest_turn_sender.return_value = COLLEAGUE
        for raw, expected in (("interrupted", True), ("running", False)):
            owner_st = await sharing_hooks.project_thread_status_for_viewer(
                {"status": raw},
                thread_id=THREAD_ID,
                meta=meta,
                viewer=OWNER,
                is_non_owner_reader=False,
            )
            assert owner_st["can_send"] is expected
        senders_db.latest_turn_sender.return_value = OWNER

        monkeypatch.setattr(
            sharing_hooks,
            "thread_has_other_senders",
            create_autospec(sharing_hooks.thread_has_other_senders, return_value=False),
        )
        solo_st = await sharing_hooks.project_thread_status_for_viewer(
            {"status": "interrupted", "interrupt_reason": "approval"},
            thread_id=THREAD_ID,
            meta=meta,
            viewer=OWNER,
            is_non_owner_reader=False,
        )
        assert solo_st == {"status": "interrupted", "interrupt_reason": "approval"}


class TestRestartResumeModelFallbackAndReportBack:
    @pytest.mark.asyncio
    async def test_post_graph_restart_resume_keeps_run_user_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            rr_db,
            "read_resume_state",
            create_autospec(
                rr_db.read_resume_state,
                return_value={
                    "user_id": OWNER,
                    "sender_id": COLLEAGUE,
                    "workspace_id": WS_ID,
                    "no_turn": False,
                    "latest_run_id": RUN_ID,
                    "status": "cancelled",
                    "error_type": None,
                    "cancel_requested_at": None,
                    "created_at": datetime(2026, 12, 22, tzinfo=UTC),
                    "metadata": {RESTART_INTERRUPTED_META: True},
                    "pending_input": None,
                    "resumes_lost_computer": False,
                },
            ),
        )
        monkeypatch.setattr(
            rr_db,
            "list_restart_stopped_tasks",
            create_autospec(rr_db.list_restart_stopped_tasks, return_value=[]),
        )
        monkeypatch.setattr(
            rr_db,
            "has_unsettled_tasks",
            create_autospec(rr_db.has_unsettled_tasks, return_value=False),
        )
        monkeypatch.setattr(
            restart_mod,
            "waits_on_user",
            create_autospec(restart_mod.waits_on_user, return_value=False),
        )
        verdict = await restart_mod.resume_verdict(
            {
                "conversation_thread_id": THREAD_ID,
                "payload": {"run_id": RUN_ID},
                "created_at": datetime.now(UTC),
            }
        )
        assert isinstance(verdict, restart_mod.OwedResume)
        assert verdict.retry_run_id is None
        assert verdict.user_id == COLLEAGUE

    @pytest.mark.asyncio
    async def test_compaction_config_forces_clear_dead_false_for_non_owner(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict[str, object] = {}

        async def _fake_resolve_turn_config(
            user_id: str,
            thread_id: str,
            *,
            named: str | None,
            held: str | None,
            fall_back: bool,
            resolve,
            clear_dead: bool = True,
        ):
            captured["clear_dead"] = clear_dead
            return SimpleNamespace(llm=SimpleNamespace(name="colleague-default"))

        monkeypatch.setattr(thread_maintenance.runtime, "agent_config", object(), raising=False)
        monkeypatch.setattr(
            thread_maintenance,
            "thread_route",
            create_autospec(
                thread_maintenance.thread_route,
                return_value=({"llm_model": "owner-only"}, SimpleNamespace(owner_id=OWNER)),
            ),
        )
        monkeypatch.setattr(
            thread_maintenance,
            "_resolver",
            create_autospec(
                thread_maintenance._resolver,
                return_value=create_autospec(thread_model.resolve_turn_config),
            ),
        )
        monkeypatch.setattr(
            thread_model,
            "resolve_turn_config",
            create_autospec(thread_model.resolve_turn_config, side_effect=_fake_resolve_turn_config),
        )
        await thread_maintenance._compaction_config(THREAD_ID, COLLEAGUE, clear_dead=True)
        assert captured["clear_dead"] is False

    @pytest.mark.asyncio
    async def test_colleague_turn_passes_fall_back_true_and_clear_dead_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict[str, object] = {}

        async def _fake_resolve_turn_config(
            user_id: str,
            thread_id: str,
            *,
            named: str | None,
            held: str | None,
            fall_back: bool,
            resolve,
            clear_dead: bool = True,
        ):
            captured["fall_back"] = fall_back
            captured["clear_dead"] = clear_dead
            return SimpleNamespace(llm=SimpleNamespace(name="colleague-default"))

        monkeypatch.setattr(
            thread_model,
            "resolve_turn_config",
            create_autospec(thread_model.resolve_turn_config, side_effect=_fake_resolve_turn_config),
        )
        monkeypatch.setattr(
            atm,
            "_is_server_notification_turn",
            create_autospec(atm._is_server_notification_turn, return_value=False),
        )

        async def _dummy_resolve(model_name: str | None) -> object:
            return object()

        await atm.resolve_turn_config_with_automation_inheritance(
            user_id=COLLEAGUE,
            thread_id=THREAD_ID,
            request=ChatRequest(messages=[{"role": "user", "content": "next"}]),
            requested_model=None,
            held_model="owner-byok-model",
            from_service=False,
            resolve=_dummy_resolve,
            colleague_turn=True,
        )
        assert captured["fall_back"] is True
        assert captured["clear_dead"] is False

    @pytest.mark.asyncio
    async def test_report_back_keeps_launcher_and_treats_revoked_as_terminal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        uid, wid = await rb_owner.turn_owner(
            {"user_id": COLLEAGUE, "workspace_id": WS_ID},
            THREAD_ID,
        )
        assert (uid, wid) == (COLLEAGUE, WS_ID)

        async def _fake_json() -> dict[str, object]:
            return {"detail": {"code": "colleague_access_revoked"}}

        fake_resp = SimpleNamespace(status=403, json=_fake_json)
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


class TestRound3Fixes:
    @pytest.mark.asyncio
    async def test_owner_ends_a_members_unanswered_pause(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            senders_db,
            "paused_turn_sender",
            create_autospec(senders_db.paused_turn_sender, return_value=COLLEAGUE),
        )
        monkeypatch.setattr(
            user_db, "names_of", create_autospec(user_db.names_of, return_value={COLLEAGUE: "Alice"})
        )
        monkeypatch.setattr(
            sharing_hooks,
            "checks_thread_senders",
            create_autospec(sharing_hooks.checks_thread_senders, return_value=True),
        )

        async def _send(caller: str) -> None:
            await sharing_hooks.check_turn_sender_guards(
                THREAD_ID,
                ChatRequest(messages=[{"role": "user", "content": "next"}]),
                caller,
                {"user_id": COLLEAGUE, "workspace_owner_id": OWNER, "workspace_id": WS_ID},
                refuse_turns_fn=refuse_others_turns,
                refuse_retry_fn=refuse_others_retry,
            )

        await _send(OWNER)
        with pytest.raises(HTTPException) as exc:
            await _send(THIRD)
        assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_a_revoked_members_old_key_names_no_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _enable_dalton_sharing(monkeypatch)
        access = create_autospec(dalton_sharing.require_thread_access, return_value=OWNER)
        monkeypatch.setattr(dalton_sharing, "require_thread_access", access)
        run = {"conversation_thread_id": THREAD_ID, "conversation_response_id": RUN_ID, "user_id": COLLEAGUE}

        async def _disclosed(thread_owner: str) -> bool:
            return await sharing_hooks.should_disclose_duplicate_run(
                run,
                COLLEAGUE,
                get_owner_fn=create_autospec(conv_db.get_thread_owner_id, return_value=thread_owner),
            )

        assert await _disclosed(OWNER) is True
        for refusal in (HTTPException(status_code=404), dalton_sharing.ColleagueAccessRevokedError()):
            access.side_effect = refusal
            # Also on the thread they started themselves in the owner's workspace.
            assert await _disclosed(OWNER) is False
            assert await _disclosed(COLLEAGUE) is False

    def test_report_sender_filter_sql_covers_command_runs(self) -> None:
        sql = sharing_hooks.report_sender_filter_sql("%s::uuid")
        assert "payload->>'user_id'" in sql
        assert "conversation_responses sr" in sql
        assert "command_runs cr" in sql
        assert "payload->>'command_id'" in sql

    @pytest.mark.asyncio
    async def test_turn_identity_flags_skips_db_for_new_thread(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            sharing_hooks,
            "checks_thread_senders",
            create_autospec(sharing_hooks.checks_thread_senders, return_value=True),
        )
        db_spy = create_autospec(sharing_hooks.thread_has_other_senders)
        monkeypatch.setattr(sharing_hooks, "thread_has_other_senders", db_spy)

        assert await sharing_hooks.turn_identity_flags(
            None, None, user_id=OWNER, ws_owner_id=OWNER, workspace_id=WS_ID, workspace={}
        ) == (True, False)
        assert await sharing_hooks.turn_identity_flags(
            None, None, user_id=COLLEAGUE, ws_owner_id=OWNER, workspace_id=WS_ID, workspace={}
        ) == (True, True)
        db_spy.assert_not_awaited()

    def test_is_thread_model_owner(self) -> None:
        assert sharing_hooks.is_thread_model_owner(SimpleNamespace(owner_id=OWNER), OWNER) is True
        assert sharing_hooks.is_thread_model_owner(SimpleNamespace(owner_id=OWNER), COLLEAGUE) is False

