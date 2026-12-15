"""Unit tests for sync22 Part 3 Step 4: authorized short thread links across
backend DM notifications, personal integration approvals, Chief of Staff /
colleague workspace tools, coverage board, cross-unit ledger, and coverage HTML.
"""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import call, create_autospec, patch

import pytest

from src.dalton import settings as dalton_settings
from src.dalton import thread_handles as dalton_th
from src.dalton.autonomy import board as board_mod
from src.dalton.database import cross_unit_requests as cur_db
from src.dalton.notify import dispatch as notify_mod
from src.dalton.services import personal_integration_approval as approval_mod
from src.dalton.services import personal_integration_guard as guard_mod
from src.dalton.tools import calendar_tools as cal_mod
from src.dalton.tools import colleague_workspace_tools as cw_mod
from src.dalton.tools import director_tools as dt_mod
from src.server.database import thread_handles as th_db
from src.server.database.conversation import threads_read
from src.server.services import thread_handles as th_svc
from src.server.services.thread_output import ThreadOutput, extract_text_from_thread
from src.tools.secretary import chief_of_staff as cos_mod
from src.tools.secretary._commands import error_command, verify_thread_owner

USER_A = "user-alpha"
USER_B = "user-beta"
WS_A = "11111111-1111-1111-1111-111111111111"
WS_B = "22222222-2222-2222-2222-222222222222"
WS_C = "33333333-3333-3333-3333-333333333333"
TID_OWN = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
TID_PRIVATE = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
TID_NO_HANDLE = "cccccccc-cccc-cccc-cccc-cccccccccccc"
REQ_1 = "99999999-9999-9999-9999-999999999991"
REQ_2 = "99999999-9999-9999-9999-999999999992"
REQ_3 = "99999999-9999-9999-9999-999999999993"
HANDLE_OWN = "nvda-margins-4821"
HANDLE_VERDICT = "nvda-verdict-7712"
PUBLIC_BASE = "https://dalton.example.com"

_REAL_RESOLVE = th_svc.resolve
_REAL_GET_THREAD = threads_read.get_thread_by_id


async def _post_notify_spec(
    targets: list[str],
    text: str,
    card: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {"ok": True, "results": []}


def _tool_payload(cmd: Any) -> dict[str, Any]:
    return json.loads(cmd.update["messages"][0].content)


def _forbid_unfiltered_handles(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guard against any accidental call to unfiltered handles()/current_handles()."""
    forbid_svc = create_autospec(
        th_svc.handles,
        side_effect=AssertionError("unfiltered thread_handles.handles() must not be called"),
    )
    forbid_db = create_autospec(
        th_db.current_handles,
        side_effect=AssertionError("unfiltered db.current_handles() must not be called"),
    )
    monkeypatch.setattr(th_svc, "handles", forbid_svc)
    monkeypatch.setattr(th_db, "current_handles", forbid_db)


def _load_render_coverage_module() -> Any:
    script_path = (
        Path(__file__).resolve().parents[3]
        / "plugins"
        / "dalton"
        / "skills"
        / "dalton-research-director"
        / "scripts"
        / "render_coverage.py"
    )
    spec = importlib.util.spec_from_file_location("dalton_render_coverage", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. src/dalton/notify/dispatch.py
# ---------------------------------------------------------------------------


def test_notify_formatters_render_handle_and_fallback_to_uuid() -> None:
    cls = notify_mod.NotifyClassification(
        category="earnings_flash",
        label_zh="财报速评",
        scope="NVDA",
    )
    body = "核心结论：毛利率超预期，详见 [分析](reports/q4.md)。"

    # With handle
    msg_h = notify_mod.format_notify_message(
        cls,
        final_text=body,
        thread_id=TID_OWN,
        thread_handle=HANDLE_OWN,
        workspace_id=WS_A,
        frontend_base_url=PUBLIC_BASE,
    )
    assert f"{PUBLIC_BASE}/chat/t/{HANDLE_OWN}?file=reports%2Fq4.md" in msg_h
    assert f"{PUBLIC_BASE}/chat/t/{HANDLE_OWN}" in msg_h
    assert TID_OWN not in msg_h

    card_h = notify_mod.build_feishu_notify_card(
        cls,
        final_text=body,
        thread_id=TID_OWN,
        thread_handle=HANDLE_OWN,
        workspace_id=WS_A,
        frontend_base_url=PUBLIC_BASE,
    )
    card_h_json = json.dumps(card_h, ensure_ascii=False)
    assert f"{PUBLIC_BASE}/chat/t/{HANDLE_OWN}?file=reports%2Fq4.md" in card_h_json
    assert f'"default_url": "{PUBLIC_BASE}/chat/t/{HANDLE_OWN}"' in card_h_json
    assert TID_OWN not in card_h_json

    # Without handle -> UUID fallback
    msg_u = notify_mod.format_notify_message(
        cls,
        final_text=body,
        thread_id=TID_OWN,
        workspace_id=WS_A,
        frontend_base_url=PUBLIC_BASE,
    )
    assert f"{PUBLIC_BASE}/chat/t/{TID_OWN}?file=reports%2Fq4.md" in msg_u
    assert f"{PUBLIC_BASE}/chat/t/{TID_OWN}" in msg_u

    card_u = notify_mod.build_feishu_notify_card(
        cls,
        final_text=body,
        thread_id=TID_OWN,
        workspace_id=WS_A,
        frontend_base_url=PUBLIC_BASE,
    )
    card_u_json = json.dumps(card_u, ensure_ascii=False)
    assert f"{PUBLIC_BASE}/chat/t/{TID_OWN}?file=reports%2Fq4.md" in card_u_json
    assert f'"default_url": "{PUBLIC_BASE}/chat/t/{TID_OWN}"' in card_u_json


@pytest.mark.asyncio
async def test_on_automation_settled_dm_uses_handle_group_keeps_uuid_and_payload_keeps_uuid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_unfiltered_handles(monkeypatch)

    monkeypatch.setattr(
        guard_mod,
        "is_thread_personal_private",
        create_autospec(guard_mod.is_thread_personal_private, return_value=False),
    )

    async def _bound_check(uid: str, target: str, *, conn: Any = None) -> bool:
        return uid == USER_A and target == "feishu:user:ou_owner"

    monkeypatch.setattr(
        guard_mod,
        "verify_personal_dm_target_bound",
        create_autospec(guard_mod.verify_personal_dm_target_bound, side_effect=_bound_check),
    )

    found = th_svc.HandledThread(TID_OWN, WS_A, HANDLE_OWN, "NVDA Q4")
    resolve_mock = create_autospec(th_svc.resolve, return_value=found)
    monkeypatch.setattr(th_svc, "resolve", resolve_mock)

    claimed_payloads: dict[str, dict[str, Any]] = {}

    async def _fake_claim(
        execution_id: str,
        channel: str,
        target: str,
        *,
        user_id: str | None = None,
        automation_id: str | None = None,
        payload: dict[str, Any] | None = None,
        conn: Any = None,
    ) -> bool:
        claimed_payloads[target] = dict(payload or {})
        return True

    sent_by_target: dict[str, tuple[str, dict[str, Any] | None]] = {}

    async def _fake_post(
        targets: list[str],
        text: str,
        card: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        for t in targets:
            sent_by_target[t] = (text, card)
        return {"ok": True, "results": [{"target": t, "ok": True} for t in targets]}

    targets_list = [
        "feishu:user:ou_owner",
        "feishu:user:ou_other",
        "feishu:chat:oc_group",
    ]
    pushed = await notify_mod.on_automation_settled(
        automation={
            "automation_id": "auto-1",
            "name": "NVDA 财报",
            "user_id": USER_A,
            "workspace_id": WS_A,
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "NVDA"},
        },
        execution_id="exec-mixed-1",
        thread_id=TID_OWN,
        workspace_id=WS_A,
        final_text="结论：业绩超预期，见 [纪要](notes/q4.md)。",
        resolve_enabled_fn=create_autospec(notify_mod.resolve_dalton_notify_enabled, return_value=True),
        resolve_overrides_fn=create_autospec(notify_mod.resolve_dalton_notify_overrides, return_value={}),
        resolve_targets_fn=create_autospec(notify_mod.resolve_dalton_notify_targets, return_value=targets_list),
        resolve_routes_fn=create_autospec(notify_mod.resolve_dalton_notify_routes, return_value={}),
        get_verdict_fn=create_autospec(notify_mod.get_verdict_for_execution, return_value=None),
        claim_target_fn=create_autospec(notify_mod.claim_target_delivery, side_effect=_fake_claim),
        mark_target_fn=create_autospec(notify_mod.mark_target_delivery, return_value=None),
        post_notify_fn=create_autospec(_post_notify_spec, side_effect=_fake_post),
        frontend_url_fn=create_autospec(notify_mod.get_dalton_frontend_url, return_value=PUBLIC_BASE),
    )

    assert pushed is True
    resolve_mock.assert_awaited_once_with(USER_A, TID_OWN)

    # Owner's verified DM receives handle links in both text and Feishu card
    dm_text, dm_card = sent_by_target["feishu:user:ou_owner"]
    assert f"{PUBLIC_BASE}/chat/t/{HANDLE_OWN}" in dm_text
    assert f"{PUBLIC_BASE}/chat/t/{HANDLE_OWN}?file=notes%2Fq4.md" in dm_text
    assert TID_OWN not in dm_text
    dm_card_str = json.dumps(dm_card, ensure_ascii=False)
    assert f"{PUBLIC_BASE}/chat/t/{HANDLE_OWN}" in dm_card_str
    assert TID_OWN not in dm_card_str

    # Group target and non-owner DM keep UUID links (no handle leak)
    for non_owner_target in ("feishu:chat:oc_group", "feishu:user:ou_other"):
        grp_text, grp_card = sent_by_target[non_owner_target]
        assert f"{PUBLIC_BASE}/chat/t/{TID_OWN}" in grp_text
        assert HANDLE_OWN not in grp_text
        grp_card_str = json.dumps(grp_card, ensure_ascii=False)
        assert f"{PUBLIC_BASE}/chat/t/{TID_OWN}" in grp_card_str
        assert HANDLE_OWN not in grp_card_str

    # Persisted payload["thread_id"] stays raw UUID for every target
    for tgt in targets_list:
        assert claimed_payloads[tgt]["thread_id"] == TID_OWN


@pytest.mark.asyncio
async def test_on_automation_settled_group_only_never_resolves_handles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_unfiltered_handles(monkeypatch)
    monkeypatch.setattr(
        guard_mod,
        "is_thread_personal_private",
        create_autospec(guard_mod.is_thread_personal_private, return_value=False),
    )
    forbid_resolve = create_autospec(
        th_svc.resolve,
        side_effect=AssertionError("group-only notify must not resolve thread handles"),
    )
    monkeypatch.setattr(th_svc, "resolve", forbid_resolve)

    captured: list[tuple[str, dict[str, Any] | None]] = []

    async def _fake_post(
        targets: list[str],
        text: str,
        card: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        captured.append((text, card))
        return {"ok": True, "results": [{"target": t, "ok": True} for t in targets]}

    pushed = await notify_mod.on_automation_settled(
        automation={
            "automation_id": "auto-group",
            "name": "行业周报",
            "user_id": USER_A,
            "workspace_id": WS_A,
            "metadata": {"dalton_kind": "director_weekly", "ticker": "Home"},
        },
        execution_id="exec-group-1",
        thread_id=TID_OWN,
        workspace_id=WS_A,
        final_text="周报摘要：需求保持景气。",
        resolve_enabled_fn=create_autospec(notify_mod.resolve_dalton_notify_enabled, return_value=True),
        resolve_overrides_fn=create_autospec(notify_mod.resolve_dalton_notify_overrides, return_value={}),
        resolve_targets_fn=create_autospec(
            notify_mod.resolve_dalton_notify_targets, return_value=["feishu:chat:oc_team"]
        ),
        resolve_routes_fn=create_autospec(notify_mod.resolve_dalton_notify_routes, return_value={}),
        get_verdict_fn=create_autospec(notify_mod.get_verdict_for_execution, return_value=None),
        claim_target_fn=create_autospec(notify_mod.claim_target_delivery, return_value=True),
        mark_target_fn=create_autospec(notify_mod.mark_target_delivery, return_value=None),
        post_notify_fn=create_autospec(_post_notify_spec, side_effect=_fake_post),
        frontend_url_fn=create_autospec(notify_mod.get_dalton_frontend_url, return_value=PUBLIC_BASE),
    )

    assert pushed is True
    forbid_resolve.assert_not_called()
    assert f"{PUBLIC_BASE}/chat/t/{TID_OWN}" in captured[0][0]
    assert f"{PUBLIC_BASE}/chat/t/{TID_OWN}" in json.dumps(captured[0][1], ensure_ascii=False)


@pytest.mark.asyncio
async def test_on_automation_settled_dm_without_handle_falls_back_to_uuid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_unfiltered_handles(monkeypatch)
    monkeypatch.setattr(
        guard_mod,
        "is_thread_personal_private",
        create_autospec(guard_mod.is_thread_personal_private, return_value=False),
    )
    monkeypatch.setattr(
        guard_mod,
        "verify_personal_dm_target_bound",
        create_autospec(guard_mod.verify_personal_dm_target_bound, return_value=True),
    )
    resolve_mock = create_autospec(
        th_svc.resolve,
        return_value=th_svc.HandledThread(TID_NO_HANDLE, WS_A, None, "Untitled"),
    )
    monkeypatch.setattr(th_svc, "resolve", resolve_mock)

    captured: list[tuple[str, dict[str, Any] | None]] = []

    async def _fake_post(
        targets: list[str],
        text: str,
        card: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        captured.append((text, card))
        return {"ok": True, "results": [{"target": t, "ok": True} for t in targets]}

    pushed = await notify_mod.on_automation_settled(
        automation={
            "automation_id": "auto-no-handle",
            "name": "NVDA 速评",
            "user_id": USER_A,
            "workspace_id": WS_A,
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "NVDA"},
        },
        execution_id="exec-no-handle-1",
        thread_id=TID_NO_HANDLE,
        workspace_id=WS_A,
        final_text="结论：无短名时回退 UUID。",
        resolve_enabled_fn=create_autospec(notify_mod.resolve_dalton_notify_enabled, return_value=True),
        resolve_overrides_fn=create_autospec(notify_mod.resolve_dalton_notify_overrides, return_value={}),
        resolve_targets_fn=create_autospec(
            notify_mod.resolve_dalton_notify_targets, return_value=["feishu:user:ou_owner"]
        ),
        resolve_routes_fn=create_autospec(notify_mod.resolve_dalton_notify_routes, return_value={}),
        get_verdict_fn=create_autospec(notify_mod.get_verdict_for_execution, return_value=None),
        claim_target_fn=create_autospec(notify_mod.claim_target_delivery, return_value=True),
        mark_target_fn=create_autospec(notify_mod.mark_target_delivery, return_value=None),
        post_notify_fn=create_autospec(_post_notify_spec, side_effect=_fake_post),
        frontend_url_fn=create_autospec(notify_mod.get_dalton_frontend_url, return_value=PUBLIC_BASE),
    )

    assert pushed is True
    resolve_mock.assert_awaited_once_with(USER_A, TID_NO_HANDLE)
    assert f"{PUBLIC_BASE}/chat/t/{TID_NO_HANDLE}" in captured[0][0]
    assert f"{PUBLIC_BASE}/chat/t/{TID_NO_HANDLE}" in json.dumps(captured[0][1], ensure_ascii=False)


# ---------------------------------------------------------------------------
# 2. src/dalton/services/personal_integration_approval.py + calendar_tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_private_thread_approval_deep_link_prefers_verified_handle_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_unfiltered_handles(monkeypatch)
    monkeypatch.setattr(
        approval_mod,
        "get_dalton_public_app_url",
        create_autospec(approval_mod.get_dalton_public_app_url, return_value=PUBLIC_BASE),
    )

    assert (
        approval_mod.build_private_thread_web_deep_link(TID_OWN, thread_handle=HANDLE_OWN)
        == f"{PUBLIC_BASE}/chat/t/{HANDLE_OWN}"
    )
    assert (
        approval_mod.build_private_thread_web_deep_link(TID_OWN)
        == f"{PUBLIC_BASE}/chat/t/{TID_OWN}"
    )

    resolve_ok = create_autospec(
        _REAL_RESOLVE,
        return_value=th_svc.HandledThread(TID_OWN, WS_A, HANDLE_OWN, "Calendar"),
    )
    monkeypatch.setattr(th_svc, "resolve", resolve_ok)

    surface = guard_mod.PersonalSurfaceVerificationResult(
        caller_user_id=USER_A,
        workspace_id=WS_A,
        thread_id=TID_OWN,
        response_id="run-1",
        turn_index=1,
        is_first_touch=False,
        first_touch_notice=None,
    )
    dm_meta = await cal_mod._notify_dm_for_web_approval(
        surface=surface, summary_text="创建日程"
    )
    resolve_ok.assert_awaited_once_with(USER_A, TID_OWN)
    assert dm_meta["web_approval_url"] == f"{PUBLIC_BASE}/chat/t/{HANDLE_OWN}"
    assert f"{PUBLIC_BASE}/chat/t/{HANDLE_OWN}" in dm_meta["dm_notice"]

    # Missing handle / unauthorized -> falls back to UUID
    resolve_none = create_autospec(_REAL_RESOLVE, return_value=None)
    monkeypatch.setattr(th_svc, "resolve", resolve_none)
    fallback_url = await approval_mod.resolve_private_thread_web_deep_link(
        USER_A, TID_NO_HANDLE
    )
    resolve_none.assert_awaited_once_with(USER_A, TID_NO_HANDLE)
    assert fallback_url == f"{PUBLIC_BASE}/chat/t/{TID_NO_HANDLE}"


@pytest.mark.asyncio
async def test_unified_dalton_thread_handle_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_unfiltered_handles(monkeypatch)

    # authorized_thread_handle returns None on exception so callers fall back to UUID
    monkeypatch.setattr(
        th_svc,
        "resolve",
        create_autospec(_REAL_RESOLVE, side_effect=RuntimeError("pool closed")),
    )
    assert await dalton_th.authorized_thread_handle(USER_A, TID_OWN) is None

    # resolve_thread_ref_with_handle delegates to resolve_thread_ref + authorized_thread_handle
    found = th_svc.HandledThread(TID_OWN, WS_A, HANDLE_OWN, "NVDA")
    resolve_mock = create_autospec(_REAL_RESOLVE, return_value=found)
    monkeypatch.setattr(th_svc, "resolve", resolve_mock)
    assert await dalton_th.resolve_thread_ref_with_handle(
        USER_A, HANDLE_OWN, "tc-1"
    ) == (TID_OWN, HANDLE_OWN)
    assert resolve_mock.await_args_list == [
        call(USER_A, HANDLE_OWN),
        call(USER_A, TID_OWN),
    ]

    # authorized_thread_handles deduplicates and returns only readable handles
    async def _batch_resolve(
        caller: str, ref: str, *, shared: bool = True
    ) -> th_svc.HandledThread | None:
        if caller == USER_A and ref == TID_OWN:
            return found
        if caller == USER_A and ref == TID_NO_HANDLE:
            return th_svc.HandledThread(TID_NO_HANDLE, WS_A, None, "Untitled")
        return None

    batch_mock = create_autospec(_REAL_RESOLVE, side_effect=_batch_resolve)
    monkeypatch.setattr(th_svc, "resolve", batch_mock)
    assert await dalton_th.authorized_thread_handles(
        USER_A, [TID_OWN, TID_OWN, TID_PRIVATE, TID_NO_HANDLE, "", None]
    ) == {TID_OWN: HANDLE_OWN}
    assert batch_mock.await_args_list == [
        call(USER_A, TID_OWN),
        call(USER_A, TID_PRIVATE),
        call(USER_A, TID_NO_HANDLE),
    ]

    # attach_handle mutates only when handle is non-empty
    payload: dict[str, Any] = {"thread_id": TID_OWN}
    dalton_th.attach_handle(payload, None)
    assert "handle" not in payload
    dalton_th.attach_handle(payload, HANDLE_OWN)
    assert payload["handle"] == HANDLE_OWN

    # build_thread_url is the single backend thread-link builder using THREAD_ROUTE_PATH
    assert dalton_th.THREAD_ROUTE_PATH == "/chat/t/"
    assert dalton_th.encode_file_query_param("reports/q4 1.md") == "reports%2Fq4%201.md"
    assert (
        dalton_th.build_thread_url(f"{PUBLIC_BASE}/", TID_OWN, HANDLE_OWN)
        == f"{PUBLIC_BASE}/chat/t/{HANDLE_OWN}"
    )
    assert (
        dalton_th.build_thread_url(PUBLIC_BASE, TID_OWN, None)
        == f"{PUBLIC_BASE}/chat/t/{TID_OWN}"
    )
    assert (
        dalton_th.build_thread_url(PUBLIC_BASE, TID_OWN, HANDLE_OWN, file_path="reports/q4.md")
        == f"{PUBLIC_BASE}/chat/t/{HANDLE_OWN}?file=reports%2Fq4.md"
    )
    assert dalton_th.build_thread_url(None, TID_OWN, HANDLE_OWN) == f"/chat/t/{HANDLE_OWN}"
    assert dalton_th.build_thread_url(PUBLIC_BASE, "", None) is None


# ---------------------------------------------------------------------------
# 3. src/tools/secretary/chief_of_staff.py (agent_output)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_output_attaches_handle_for_authorized_handle_and_uuid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_unfiltered_handles(monkeypatch)
    found = th_svc.HandledThread(TID_OWN, WS_A, HANDLE_OWN, "NVDA Margins")
    resolve = create_autospec(th_svc.resolve, return_value=found)
    verify = create_autospec(verify_thread_owner, return_value=None)
    extract = create_autospec(
        extract_text_from_thread,
        return_value=ThreadOutput(workspace_id=WS_A, status="completed", text="75% GM"),
    )
    monkeypatch.setattr(th_svc, "resolve", resolve)
    monkeypatch.setattr(cos_mod, "verify_thread_owner", verify)

    with patch("src.server.services.thread_output.extract_text_from_thread", extract):
        # By handle: delegates to resolve_thread_ref + authorized_thread_handle and returns handle
        cmd_h = await cos_mod.agent_output.ainvoke(
            {"name": "agent_output", "args": {"thread_id": HANDLE_OWN}, "id": "c-h", "type": "tool_call"},
            config={"configurable": {"user_id": USER_A}},
        )
        assert resolve.await_args_list == [call(USER_A, HANDLE_OWN), call(USER_A, TID_OWN)]
        body_h = _tool_payload(cmd_h)
        assert body_h["thread_id"] == TID_OWN
        assert body_h["handle"] == HANDLE_OWN

        # By UUID: resolves authorized handle after verify_thread_owner
        resolve.reset_mock()
        cmd_u = await cos_mod.agent_output.ainvoke(
            {"name": "agent_output", "args": {"thread_id": TID_OWN}, "id": "c-u", "type": "tool_call"},
            config={"configurable": {"user_id": USER_A}},
        )
        resolve.assert_awaited_once_with(USER_A, TID_OWN)
        body_u = _tool_payload(cmd_u)
        assert body_u["thread_id"] == TID_OWN
        assert body_u["handle"] == HANDLE_OWN

    # Unauthorized UUID: verify_thread_owner denies and never leaks handle
    monkeypatch.setattr(th_svc, "resolve", create_autospec(_REAL_RESOLVE, return_value=None))
    deny_verify = create_autospec(
        verify_thread_owner,
        return_value=error_command("thread not found or not owned by user", "c-deny"),
    )
    monkeypatch.setattr(cos_mod, "verify_thread_owner", deny_verify)
    cmd_deny = await cos_mod.agent_output.ainvoke(
        {"name": "agent_output", "args": {"thread_id": TID_PRIVATE}, "id": "c-deny", "type": "tool_call"},
        config={"configurable": {"user_id": USER_A}},
    )
    deny_body = _tool_payload(cmd_deny)
    assert deny_body["success"] is False
    assert "handle" not in deny_body


# ---------------------------------------------------------------------------
# 4. src/dalton/tools/colleague_workspace_tools.py
# ---------------------------------------------------------------------------


def test_colleague_workspace_link_extractors_handle_short_links() -> None:
    # Handle link passed to workspace_id triggers thread-link hint
    wid, hint = cw_mod.extract_workspace_id(f"{PUBLIC_BASE}/chat/t/{HANDLE_OWN}?tab=1")
    assert wid is None
    assert hint is not None and HANDLE_OWN in hint and "read_thread" in hint

    # Markdown handle link passed to workspace_id also triggers hint
    wid_md, hint_md = cw_mod.extract_workspace_id(f"[NVDA](/chat/t/{HANDLE_OWN})")
    assert wid_md is None
    assert hint_md is not None and HANDLE_OWN in hint_md

    # Hyphenless UUID thread link also reuses shared thread_ref() parser
    hyphenless = TID_OWN.replace("-", "")
    wid_hex, hint_hex = cw_mod.extract_workspace_id(f"/chat/t/{hyphenless}")
    assert wid_hex is None
    assert hint_hex is not None and TID_OWN in hint_hex and "read_thread" in hint_hex

    # extract_thread_id accepts handle link
    tid, err_tid = cw_mod.extract_thread_id(f"{PUBLIC_BASE}/chat/t/{HANDLE_OWN}#top")
    assert err_tid is None
    assert tid == HANDLE_OWN


@pytest.mark.asyncio
async def test_colleague_workspace_read_thread_preserves_dual_identity_check_with_handle_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_unfiltered_handles(monkeypatch)
    monkeypatch.setattr(
        cw_mod, "has_capability", create_autospec(cw_mod.has_capability, return_value=True)
    )
    monkeypatch.setattr(
        cw_mod, "get_user_tier", create_autospec(cw_mod.get_user_tier, return_value="internal")
    )
    monkeypatch.setattr(
        cw_mod,
        "classify_owner_tier",
        create_autospec(cw_mod.classify_owner_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        cw_mod,
        "require_workspace_access",
        create_autospec(cw_mod.require_workspace_access, return_value=None),
    )
    ws_rows = {
        WS_B: {"workspace_id": WS_B, "user_id": USER_B, "status": "active"},
        WS_C: {"workspace_id": WS_C, "user_id": USER_A, "status": "active"},
    }

    async def _fake_get_ws(ws_id: str, **kwargs: Any) -> dict[str, Any] | None:
        return ws_rows.get(ws_id)

    monkeypatch.setattr(
        cw_mod, "get_workspace", create_autospec(cw_mod.get_workspace, side_effect=_fake_get_ws)
    )
    monkeypatch.setattr(
        cw_mod,
        "get_thread_auth_meta",
        create_autospec(
            threads_read.get_thread_auth_meta,
            return_value={"workspace_id": WS_C, "user_id": USER_A},
        ),
    )
    monkeypatch.setattr(
        cw_mod,
        "mark_run_outbound_blocked",
        create_autospec(cw_mod.mark_run_outbound_blocked, return_value=True),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_sharing_auth_enabled",
        create_autospec(dalton_settings.is_dalton_sharing_auth_enabled, return_value=False),
    )
    found = th_svc.HandledThread(TID_OWN, WS_C, HANDLE_OWN, "Own Note")
    resolve = create_autospec(th_svc.resolve, return_value=found)
    monkeypatch.setattr(th_svc, "resolve", resolve)

    # Caller A is in colleague B's workspace (dual identities = [USER_A, USER_B]).
    # USER_A can read TID_OWN, but USER_B cannot -> dual verify MUST refuse.
    async def _deny_user_b(
        tid: str, uid: str, call_id: str, **kwargs: Any
    ) -> Any:
        if uid == USER_B:
            return error_command("thread not found", call_id)
        return None

    monkeypatch.setattr(
        cw_mod,
        "verify_thread_owner",
        create_autospec(cw_mod.verify_thread_owner, side_effect=_deny_user_b),
    )
    extract = create_autospec(
        extract_text_from_thread,
        side_effect=AssertionError("extract must not run when owner_b lacks read access"),
    )
    monkeypatch.setattr(cw_mod, "extract_text_from_thread", extract)

    tool = cw_mod.create_colleague_workspace_tools()[0]
    cmd = await tool.ainvoke(
        {
            "name": "colleague_workspace",
            "args": {
                "action": "read_thread",
                "thread_id": f"{PUBLIC_BASE}/chat/t/{HANDLE_OWN}?view=1",
            },
            "id": "call-dual-1",
            "type": "tool_call",
        },
        config={
            "configurable": {
                "user_id": USER_A,
                "workspace_id": WS_B,
                "workspace_owner_id": USER_B,
            }
        },
    )

    resolve.assert_awaited_once_with(USER_A, HANDLE_OWN)
    assert _tool_payload(cmd) == {"success": False, "error": "thread not found"}


# ---------------------------------------------------------------------------
# 5. src/dalton/autonomy/board.py
# ---------------------------------------------------------------------------


class _FakeCursor:
    async def __aenter__(self) -> "_FakeCursor": ...
    async def __aexit__(self, *args: Any) -> None: ...
    async def execute(self, sql: str, params: Any = None) -> None: ...
    async def fetchall(self) -> list[dict[str, Any]]: ...
    async def fetchone(self) -> dict[str, Any] | None: ...


class _FakeTx:
    async def __aenter__(self) -> "_FakeTx": ...
    async def __aexit__(self, *args: Any) -> None: ...


class _FakeConn:
    async def __aenter__(self) -> "_FakeConn": ...
    async def __aexit__(self, *args: Any) -> None: ...
    def cursor(self, *args: Any, **kwargs: Any) -> _FakeCursor: ...
    def transaction(self) -> _FakeTx: ...


@pytest.mark.asyncio
async def test_coverage_board_attaches_only_authorized_thread_handles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_unfiltered_handles(monkeypatch)

    cur = create_autospec(_FakeCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = None
    last_sql: dict[str, str] = {"sql": ""}

    async def _exec(sql: str, params: Any = None) -> None:
        last_sql["sql"] = " ".join(str(sql).split())

    cur.execute.side_effect = _exec

    def _fetchall() -> list[dict[str, Any]]:
        sql = last_sql["sql"]
        if "FROM workspaces" in sql:
            return [
                {
                    "workspace_id": WS_A,
                    "user_id": USER_A,
                    "name": "NVDA",
                    "description": "",
                    "status": "active",
                    "updated_at": datetime(2026, 12, 15, tzinfo=timezone.utc),
                    "config": {},
                },
                {
                    "workspace_id": WS_B,
                    "user_id": USER_A,
                    "name": "AMD",
                    "description": "",
                    "status": "active",
                    "updated_at": datetime(2026, 12, 15, tzinfo=timezone.utc),
                    "config": {},
                },
            ]
        if "dalton_knowledge_versions" in sql:
            return [
                {
                    "workspace_id": WS_A,
                    "doc_key": "company",
                    "version_no": 1,
                    "content": {"ticker": "NVDA", "name": "NVIDIA"},
                    "created_at": None,
                },
                {
                    "workspace_id": WS_B,
                    "doc_key": "company",
                    "version_no": 1,
                    "content": {"ticker": "AMD", "name": "AMD"},
                    "created_at": None,
                },
            ]
        if "FROM dalton_verdicts" in sql:
            return [
                {
                    "workspace_id": WS_A,
                    "verdict_id": "v-1",
                    "verdict_at": datetime(2026, 12, 15, tzinfo=timezone.utc),
                    "word": "THESIS_STRENGTHENED",
                    "trigger_kind": "earnings",
                    "trigger_ref": None,
                    "progress": None,
                    "next_due": None,
                    "payload": {"summary": "strong"},
                    "conversation_thread_id": TID_OWN,
                    "created_at": datetime(2026, 12, 15, tzinfo=timezone.utc),
                },
                {
                    "workspace_id": WS_B,
                    "verdict_id": "v-2",
                    "verdict_at": datetime(2026, 12, 15, tzinfo=timezone.utc),
                    "word": "NO_CHANGE",
                    "trigger_kind": "earnings",
                    "trigger_ref": None,
                    "progress": None,
                    "next_due": None,
                    "payload": {"summary": "steady"},
                    "conversation_thread_id": TID_PRIVATE,
                    "created_at": datetime(2026, 12, 15, tzinfo=timezone.utc),
                },
            ]
        if "FROM dalton_publish_requests" in sql:
            return [
                {
                    "publish_request_id": "pr-1",
                    "workspace_id": WS_A,
                    "conversation_thread_id": TID_OWN,
                    "kind": "earnings_flash",
                    "title": "NVDA 纪要",
                    "slug": "nvda",
                    "draft_path": "draft.md",
                    "review": None,
                    "created_at": datetime(2026, 12, 15, tzinfo=timezone.utc),
                },
                {
                    "publish_request_id": "pr-2",
                    "workspace_id": WS_B,
                    "conversation_thread_id": TID_PRIVATE,
                    "kind": "earnings_flash",
                    "title": "AMD 纪要",
                    "slug": "amd",
                    "draft_path": "draft.md",
                    "review": None,
                    "created_at": datetime(2026, 12, 15, tzinfo=timezone.utc),
                },
            ]
        return []

    cur.fetchall.side_effect = _fetchall
    cur.fetchone.return_value = {"cnt": 0}
    conn = create_autospec(_FakeConn, instance=True)
    conn.__aenter__.return_value = conn
    conn.__aexit__.return_value = None
    tx = create_autospec(_FakeTx, instance=True)
    tx.__aenter__.return_value = tx
    tx.__aexit__.return_value = None
    conn.transaction.return_value = tx
    conn.cursor.return_value = cur

    monkeypatch.setattr(
        board_mod,
        "get_budget_today",
        create_autospec(
            board_mod.get_budget_today,
            return_value={"cap_usd": 10.0, "spent_usd": 1.0, "open_reserved_usd": 0.0},
        ),
    )
    monkeypatch.setattr(board_mod, "get_db_connection", lambda: conn)
    monkeypatch.setattr(
        board_mod,
        "get_user_coverage",
        create_autospec(board_mod.get_user_coverage, return_value={}),
    )
    monkeypatch.setattr(
        board_mod,
        "is_coverage_units_enabled",
        create_autospec(board_mod.is_coverage_units_enabled, return_value=False),
    )

    async def _fake_resolve(
        caller: str, ref: str, *, shared: bool = True
    ) -> th_svc.HandledThread | None:
        if caller == USER_A and ref == TID_OWN:
            return th_svc.HandledThread(TID_OWN, WS_A, HANDLE_VERDICT, "NVDA")
        # Private / unreadable thread -> denied
        return None

    resolve_mock = create_autospec(th_svc.resolve, side_effect=_fake_resolve)
    monkeypatch.setattr(th_svc, "resolve", resolve_mock)

    board = await board_mod.build_coverage_board(user_id=USER_A)

    approvals = {a["request_id"]: a for a in board["pending_approvals"]}
    assert approvals["pr-1"]["thread_handle"] == HANDLE_VERDICT
    assert "thread_handle" not in approvals["pr-2"]

    comps = {c["ticker"]: c for c in board["companies"]}
    assert comps["NVDA"]["last_verdict"]["thread_handle"] == HANDLE_VERDICT
    assert "thread_handle" not in comps["AMD"]["last_verdict"]


# ---------------------------------------------------------------------------
# 6. src/dalton/tools/director_tools.py (dalton_cross_unit_request)
# ---------------------------------------------------------------------------


def _build_cross_unit_tool(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(
        dt_mod, "has_capability", create_autospec(dt_mod.has_capability, return_value=True)
    )
    monkeypatch.setattr(
        dt_mod,
        "is_coverage_units_enabled",
        create_autospec(dt_mod.is_coverage_units_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dt_mod,
        "verify_workspace_access",
        create_autospec(dt_mod.verify_workspace_access, return_value=None),
    )
    tools = {t.name: t for t in dt_mod.build_director_tools(role="chief_of_staff")}
    return tools["dalton_cross_unit_request"]


@pytest.mark.asyncio
async def test_cross_unit_request_update_resolves_handle_and_verifies_target_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_unfiltered_handles(monkeypatch)
    tool = _build_cross_unit_tool(monkeypatch)
    cfg = {"configurable": {"user_id": USER_A}}

    existing_row = {
        "request_id": REQ_1,
        "owner_user_id": USER_A,
        "status": "open",
        "target_workspace_id": WS_A,
        "dispatch_thread_id": None,
        "result": [],
    }
    monkeypatch.setattr(
        cur_db, "get_request", create_autospec(cur_db.get_request, return_value=existing_row)
    )

    # 1) Valid handle resolving to a thread inside WS_A -> writes UUID, returns handle
    found_ok = th_svc.HandledThread(TID_OWN, WS_A, HANDLE_OWN, "NVDA Dispatch")
    resolve_ok = create_autospec(_REAL_RESOLVE, return_value=found_ok)
    monkeypatch.setattr(th_svc, "resolve", resolve_ok)
    get_thread_ok = create_autospec(
        _REAL_GET_THREAD,
        return_value={"thread_id": TID_OWN, "workspace_id": WS_A},
    )
    monkeypatch.setattr(threads_read, "get_thread_by_id", get_thread_ok)
    update_mock = create_autospec(
        cur_db.update_request,
        return_value={
            **existing_row,
            "status": "dispatched",
            "dispatch_thread_id": TID_OWN,
        },
    )
    monkeypatch.setattr(cur_db, "update_request", update_mock)

    res_ok = json.loads(
        await tool.ainvoke(
            {
                "action": "update",
                "request_id": REQ_1,
                "status": "dispatched",
                "dispatch_thread_id": HANDLE_OWN,
            },
            config=cfg,
        )
    )
    assert res_ok["ok"] is True
    assert resolve_ok.await_args_list == [call(USER_A, HANDLE_OWN), call(USER_A, TID_OWN)]
    get_thread_ok.assert_awaited_once_with(TID_OWN)
    assert update_mock.call_args.kwargs["dispatch_thread_id"] == TID_OWN
    assert res_ok["request"]["dispatch_thread_id"] == TID_OWN
    assert res_ok["request"]["dispatch_thread_handle"] == HANDLE_OWN

    # 2) Handle resolves to a thread in a DIFFERENT workspace -> invalid_dispatch_thread
    get_thread_wrong_ws = create_autospec(
        _REAL_GET_THREAD,
        return_value={"thread_id": TID_OWN, "workspace_id": WS_B},
    )
    monkeypatch.setattr(threads_read, "get_thread_by_id", get_thread_wrong_ws)
    res_wrong_ws = json.loads(
        await tool.ainvoke(
            {
                "action": "update",
                "request_id": REQ_1,
                "status": "dispatched",
                "dispatch_thread_id": HANDLE_OWN,
            },
            config=cfg,
        )
    )
    assert res_wrong_ws["ok"] is False
    assert res_wrong_ws["error"] == "invalid_dispatch_thread"

    # 3) Unreadable / unknown handle -> refused before get_thread_by_id
    monkeypatch.setattr(th_svc, "resolve", create_autospec(_REAL_RESOLVE, return_value=None))
    forbid_get_thread = create_autospec(
        _REAL_GET_THREAD,
        side_effect=AssertionError("get_thread_by_id must not run on unresolved handle"),
    )
    monkeypatch.setattr(threads_read, "get_thread_by_id", forbid_get_thread)
    res_unreadable = json.loads(
        await tool.ainvoke(
            {
                "action": "update",
                "request_id": REQ_1,
                "status": "dispatched",
                "dispatch_thread_id": "secret-colleague-9999",
            },
            config=cfg,
        )
    )
    assert res_unreadable["ok"] is False
    assert res_unreadable["error"] == "invalid_dispatch_thread"


@pytest.mark.asyncio
async def test_cross_unit_request_list_and_update_never_leak_unreadable_thread_handles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_unfiltered_handles(monkeypatch)
    tool = _build_cross_unit_tool(monkeypatch)
    cfg = {"configurable": {"user_id": USER_A}}

    async def _fake_resolve(
        caller: str, ref: str, *, shared: bool = True
    ) -> th_svc.HandledThread | None:
        if caller == USER_A and ref == TID_OWN:
            return th_svc.HandledThread(TID_OWN, WS_A, HANDLE_OWN, "Readable")
        if caller == USER_A and ref == TID_NO_HANDLE:
            return th_svc.HandledThread(TID_NO_HANDLE, WS_A, None, "No handle")
        # TID_PRIVATE is a colleague's private thread -> caller has no read access
        return None

    monkeypatch.setattr(th_svc, "resolve", create_autospec(th_svc.resolve, side_effect=_fake_resolve))

    # list: readable+handle gets dispatch_thread_handle; private and no-handle do not
    monkeypatch.setattr(
        cur_db,
        "list_requests",
        create_autospec(
            cur_db.list_requests,
            return_value=[
                {"request_id": REQ_1, "status": "dispatched", "dispatch_thread_id": TID_OWN},
                {"request_id": REQ_2, "status": "dispatched", "dispatch_thread_id": TID_PRIVATE},
                {"request_id": REQ_3, "status": "dispatched", "dispatch_thread_id": TID_NO_HANDLE},
            ],
        ),
    )
    listed = json.loads(await tool.ainvoke({"action": "list"}, config=cfg))
    assert listed["ok"] is True
    by_id = {r["request_id"]: r for r in listed["requests"]}
    assert by_id[REQ_1]["dispatch_thread_handle"] == HANDLE_OWN
    assert "dispatch_thread_handle" not in by_id[REQ_2]
    assert "dispatch_thread_handle" not in by_id[REQ_3]

    # update (cancelling a row whose historical dispatch_thread_id is now private/unreadable):
    # must NOT leak dispatch_thread_handle
    monkeypatch.setattr(
        cur_db,
        "get_request",
        create_autospec(
            cur_db.get_request,
            return_value={
                "request_id": REQ_2,
                "owner_user_id": USER_A,
                "status": "dispatched",
                "target_workspace_id": WS_B,
                "dispatch_thread_id": TID_PRIVATE,
                "result": [],
            },
        ),
    )
    monkeypatch.setattr(
        cur_db,
        "update_request",
        create_autospec(
            cur_db.update_request,
            return_value={
                "request_id": REQ_2,
                "status": "cancelled",
                "dispatch_thread_id": TID_PRIVATE,
            },
        ),
    )
    updated = json.loads(
        await tool.ainvoke(
            {"action": "update", "request_id": REQ_2, "status": "cancelled"},
            config=cfg,
        )
    )
    assert updated["ok"] is True
    assert updated["request"]["dispatch_thread_id"] == TID_PRIVATE
    assert "dispatch_thread_handle" not in updated["request"]


# ---------------------------------------------------------------------------
# 7. plugins/dalton/skills/dalton-research-director/scripts/render_coverage.py
# ---------------------------------------------------------------------------


def test_render_coverage_html_renders_handle_and_falls_back_to_uuid() -> None:
    rc_mod = _load_render_coverage_module()
    html_out = rc_mod.render_coverage_html(
        {
            "date": "2026-12-15",
            "tz": "Asia/Shanghai",
            "budget": {"cap_usd": 20.0, "spent_usd": 3.5, "remaining_usd": 16.5},
            "companies": [],
            "pending_approvals": [
                {
                    "ticker": "NVDA",
                    "title": "Q4 纪要",
                    "thread_id": TID_OWN,
                    "thread_handle": HANDLE_OWN,
                },
                {
                    "ticker": "AMD",
                    "title": "Q4 点评",
                    "thread_id": TID_NO_HANDLE,
                },
            ],
            "pm_handoffs": [],
        }
    )

    assert f'<a href="/chat/t/{HANDLE_OWN}"><code>{HANDLE_OWN}</code></a>' in html_out
    assert f'<a href="/chat/t/{TID_OWN}">' not in html_out
    assert f'<a href="/chat/t/{TID_NO_HANDLE}"><code>{TID_NO_HANDLE[:8]}</code></a>' in html_out


# ---------------------------------------------------------------------------
# 8. src/dalton/database/channel_gateway.py (I-4 authorized handle lookup)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_channel_gateway_i4_omits_thread_handle_after_read_access_revoked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager
    import psycopg
    from src.dalton.database import channel_gateway as cg_db

    _forbid_unfiltered_handles(monkeypatch)

    current_tier = {"value": "internal"}
    inbound_row_state: dict[str, Any] = {
        "platform": "feishu",
        "chat_type": "dm",
        "chat_address": "feishu:@me",
        "thread_scope_key": "dm:ou_alice",
        "thread_id": TID_OWN,
        "run_id": "run-1",
        "external_thread_id": "feishu:dm:ou_alice:gen:1",
    }

    async def _fake_get_user_tier(uid: str, *, conn: Any = None) -> str:
        return current_tier["value"]

    monkeypatch.setattr(
        cg_db,
        "get_user_tier",
        create_autospec(cg_db.get_user_tier, side_effect=_fake_get_user_tier),
    )
    monkeypatch.setattr(
        cg_db,
        "has_capability",
        create_autospec(cg_db.has_capability, return_value=False),
    )

    # Real `authorized_thread_handle` delegates to `th_svc.resolve(caller, tid)`:
    # succeeds while Alice has read access, returns None after she loses access
    # (e.g., downgraded to external / colleague workspace access revoked per #956).
    async def _fake_resolve(
        caller: str,
        ref: str,
        *,
        shared: bool = True,
    ) -> th_svc.HandledThread | None:
        if current_tier["value"] == "internal" and caller == USER_A and ref == TID_OWN:
            return th_svc.HandledThread(
                thread_id=TID_OWN,
                workspace_id=WS_B,
                title="Colleague DM Thread",
                handle=HANDLE_OWN,
            )
        return None

    resolve_spy = create_autospec(_REAL_RESOLVE, side_effect=_fake_resolve)
    monkeypatch.setattr(th_svc, "resolve", resolve_spy)

    def _make_fake_conn() -> Any:
        cursor = create_autospec(psycopg.AsyncCursor, instance=True)
        last_sql = {"sql": ""}

        async def _execute(sql: Any, params: Any = None) -> None:
            last_sql["sql"] = " ".join(str(sql).split())

        async def _fetchone() -> Any:
            if "FROM dalton_channel_inbound_events" in last_sql["sql"]:
                return dict(inbound_row_state)
            return None

        async def _fetchall() -> list[Any]:
            return []

        cursor.execute.side_effect = _execute
        cursor.fetchone.side_effect = _fetchone
        cursor.fetchall.side_effect = _fetchall

        @asynccontextmanager
        async def _cursor_cm(*args: Any, **kwargs: Any):
            yield cursor

        conn = create_autospec(psycopg.AsyncConnection, instance=True)
        conn.cursor.side_effect = _cursor_cm
        return conn

    # 1. Authorized DM caller gets the thread handle via `authorized_thread_handle`
    state_allowed = await cg_db.get_channel_internal_state(
        user_id=USER_A,
        thread_id=TID_OWN,
        platform="feishu",
        conn=_make_fake_conn(),
    )
    assert state_allowed["thread_handle"] == HANDLE_OWN
    assert state_allowed["current_conversation"]["thread_handle"] == HANDLE_OWN
    assert resolve_spy.await_count == 1
    assert resolve_spy.await_args.args == (USER_A, TID_OWN)

    # 2. After caller loses read access (downgraded to external / access revoked),
    #    historical DM inbound row still matches in DB, but I-4 MUST NOT leak handle.
    current_tier["value"] = "external"
    state_revoked = await cg_db.get_channel_internal_state(
        user_id=USER_A,
        thread_id=TID_OWN,
        platform="feishu",
        conn=_make_fake_conn(),
    )
    assert state_revoked["current_conversation"]["thread_id"] == TID_OWN
    assert state_revoked["thread_handle"] is None
    assert "thread_handle" not in state_revoked["current_conversation"]
    assert resolve_spy.await_count == 2

    # 3. Group chat inbound row never resolves or returns a handle.
    current_tier["value"] = "internal"
    inbound_row_state["chat_type"] = "group"
    inbound_row_state["chat_address"] = "feishu:oc_group_1"
    state_group = await cg_db.get_channel_internal_state(
        user_id=USER_A,
        thread_id=TID_OWN,
        platform="feishu",
        conn=_make_fake_conn(),
    )
    assert state_group["thread_handle"] is None
    assert "thread_handle" not in state_group["current_conversation"]
    assert resolve_spy.await_count == 2
