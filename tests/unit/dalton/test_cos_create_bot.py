"""Tests for Chief of Staff ``manage_threads(action="create_bot")``."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers
from starlette.requests import Request

from harness.agent.wire import REJECTED_WITH_FEEDBACK, REJECTED_WITHOUT_FEEDBACK
from src.dalton import channel_action_tokens as cat
from src.dalton.tools import bot_tools as tool_mod
from src.dalton.tools.bot_tools import CREATE_BOT_ACTION_TYPE
from src.dalton.turn_origin import TURN_SENDER_TOKEN_KEY
from src.server.database import bots as bots_db
from src.server.database import user as user_db
from src.server.database import workspace as workspace_db
from src.server.database.conversation import threads_read
from src.server.dependencies.principal import Principal
from src.server.handlers.checkpoint_handler import (
    WEB_CONFIRM_ACTION_TYPES,
    settle_resume_request,
)
from src.server.models.bot import BotCreateIn
from src.server.models.chat import ChatRequest, HITLDecision, HITLResponse
from src.server.services.bots import service as bots_service
from src.tools.secretary import _commands as commands_mod
from src.tools.secretary._commands import hitl_confirm as real_hitl_confirm
from src.tools.secretary._commands import puts_card
from src.tools.secretary.chief_of_staff import chief_of_staff_threads
from tests.unit.server.test_cos_confirm_authenticity import (
    INTERRUPT_ID,
    OWNER_ID,
    THREAD_ID,
    _make_raw_request,
    _set_auth_mode,
    _setup_checkpointer,
)

_CALL_ID = "call_create_bot_1"
_HOME_WS_ID = str(uuid4())
_OWN_WS_ID = str(uuid4())
_BOT_ID = str(uuid4())
_BOT_THREAD_ID = str(uuid4())
_REAL_INTERRUPT = commands_mod.interrupt
_REAL_GET_META = threads_read.get_thread_auth_meta
_REAL_ENABLED = bots_service.enabled
_REAL_LIST_HANDLES = bots_db.list_handles
_REAL_LOAD_PRESETS = tool_mod.load_declared_bot_presets
_REAL_OWN_WS = bots_service.own_workspace_id
_REAL_GET_WS = workspace_db.get_workspace
_REAL_GET_USER = user_db.get_user
_REAL_CREATE_BOT = bots_service.create_bot

_SAMPLE_PRESETS: list[dict[str, Any]] = [
    {
        "id": "research-director",
        "handle": "director",
        "name": {"zh-CN": "研究总监", "en-US": "Chief of Staff"},
        "summary": {"zh-CN": "统筹工作区", "en-US": "Coordinate workspaces"},
        "description": {
            "zh-CN": "统筹所有工作区的研究与派活。",
            "en-US": "Coordinate research and hand-offs across workspaces.",
        },
        "work_style": "auto",
        "reply_style": "one_answer",
    }
]


def _make_config(
    *,
    user_id: str = OWNER_ID,
    thread_id: str = THREAD_ID,
    origin: str = "user",
    locale: str | None = "zh-CN",
    extra_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    configurable: dict[str, Any] = {
        "user_id": user_id,
        "thread_id": thread_id,
        **(extra_cfg or {}),
    }
    metadata: dict[str, Any] = {"origin": origin}
    if locale is not None:
        metadata["locale"] = locale
    return {"configurable": configurable, "metadata": metadata}


def _make_channel_request(
    headers: dict[str, str],
    *,
    claim_state: dict[str, Any] | None = None,
) -> Request:
    req = create_autospec(Request, instance=True)
    req.headers = Headers(headers)
    req.state = SimpleNamespace()
    if claim_state is not None:
        req.state.dalton_channel_resume_claim = claim_state
    return req


def _bot_row(
    *,
    body: BotCreateIn | None = None,
    conv_handle: str | None = "director-4821",
    conv_workspace_id: str | None = None,
) -> dict[str, Any]:
    ws_id = conv_workspace_id or (
        body.workspace_id if body and body.reach == "workspace" else _HOME_WS_ID
    )
    return {
        "bot_id": _BOT_ID,
        "user_id": OWNER_ID,
        "name": body.name if body else "Alpha Bot",
        "handle": body.handle if body else "alpha-bot",
        "description": body.description if body else "Tracks alpha ideas.",
        "reach": body.reach if body else "all",
        "workspace_id": body.workspace_id if body else None,
        "thread_id": _BOT_THREAD_ID,
        "conversation": {
            "conversation_thread_id": _BOT_THREAD_ID,
            "workspace_id": ws_id,
            "handle": conv_handle,
        },
    }


class _BotWorld:
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        enabled: bool | list[bool] = True,
        thread_meta: dict[str, Any] | None = None,
        existing_handles: set[str] | None = None,
        presets: list[dict[str, Any]] | None = None,
        answer: str = "approve",
        decision_message: str | None = None,
        override_token: str | None = None,
        scope_changed: bool = False,
        conv_handle: str | None = "director-4821",
        workspace_name: str = "NVDA Research",
        own_ws_error: HTTPException | None = None,
        user_locale: str | None = "zh-CN",
    ) -> None:
        self.cards_shown: list[dict[str, Any]] = []
        self.created_bodies: list[tuple[str, BotCreateIn]] = []

        if isinstance(enabled, list):
            enabled_iter = iter(enabled)

            async def _enabled(_user_id: str) -> bool:
                return next(enabled_iter)

            enabled_spec = create_autospec(_REAL_ENABLED, side_effect=_enabled)
        else:
            enabled_spec = create_autospec(_REAL_ENABLED, return_value=enabled)

        meta = (
            {"user_id": OWNER_ID, "workspace_owner_id": OWNER_ID}
            if thread_meta is None
            else thread_meta
        )
        self.get_meta = create_autospec(_REAL_GET_META, return_value=meta)
        self.enabled = enabled_spec
        self.list_handles = create_autospec(
            _REAL_LIST_HANDLES, return_value=set(existing_handles or set())
        )
        self.load_presets = create_autospec(
            _REAL_LOAD_PRESETS,
            return_value=list(_SAMPLE_PRESETS if presets is None else presets),
        )

        async def _own_ws(_user_id: str, ws_id: str) -> str:
            if own_ws_error is not None:
                raise own_ws_error
            return ws_id

        self.own_workspace = create_autospec(_REAL_OWN_WS, side_effect=_own_ws)
        self.get_workspace = create_autospec(
            _REAL_GET_WS,
            return_value={"workspace_id": _OWN_WS_ID, "name": workspace_name},
        )
        self.get_user = create_autospec(
            _REAL_GET_USER,
            return_value={"user_id": OWNER_ID, "locale": user_locale},
        )

        async def _create_bot(uid: str, body: BotCreateIn) -> dict[str, Any]:
            self.created_bodies.append((uid, body))
            return _bot_row(body=body, conv_handle=conv_handle)

        self.create_bot = create_autospec(_REAL_CREATE_BOT, side_effect=_create_bot)

        def _fake_hitl(action_type: str, payload: dict[str, Any]) -> tuple[bool, dict]:
            self.cards_shown.append({"type": action_type, **payload})
            decision: dict[str, Any] = {"type": answer}
            if answer == "approve":
                decision["confirm_token"] = (
                    override_token
                    if override_token is not None
                    else payload["confirm_token"]
                )
            if decision_message is not None:
                decision["message"] = decision_message
            resp: dict[str, Any] = {"decisions": [decision]}
            if scope_changed:
                resp["scope_changed"] = True
            return (answer == "approve" and not scope_changed), resp

        self.hitl = create_autospec(real_hitl_confirm, side_effect=_fake_hitl)

        monkeypatch.setattr(tool_mod, "get_thread_auth_meta", self.get_meta)
        monkeypatch.setattr(tool_mod.bots_service, "enabled", self.enabled)
        monkeypatch.setattr(tool_mod.bots_db, "list_handles", self.list_handles)
        monkeypatch.setattr(tool_mod, "load_declared_bot_presets", self.load_presets)
        monkeypatch.setattr(tool_mod.bots_service, "own_workspace_id", self.own_workspace)
        monkeypatch.setattr(tool_mod, "get_workspace", self.get_workspace)
        monkeypatch.setattr(user_db, "get_user", self.get_user)
        monkeypatch.setattr(tool_mod.bots_service, "create_bot", self.create_bot)
        monkeypatch.setattr(tool_mod, "hitl_confirm", self.hitl)


async def _invoke_create_bot(
    bot: dict[str, Any] | None,
    *,
    workspace_id: str | None = None,
    config: dict[str, Any] | None = None,
) -> tuple[str, Any]:
    cmd = await chief_of_staff_threads.coroutine(
        action="create_bot",
        config=config if config is not None else _make_config(),
        workspace_id=workspace_id,
        bot=bot,
        tool_call_id=_CALL_ID,
    )
    msg = cmd.update["messages"][0]
    return msg.content, msg


# --- 1. Custom and preset creation --------------------------------------------


@pytest.mark.asyncio
async def test_custom_all_workspace_bot_creation_and_card_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _BotWorld(monkeypatch, workspace_name="Semiconductors")
    raw, _ = await _invoke_create_bot(
        {
            "name": "Macro Watcher",
            "handle": "@Macro-Watch",
            "description": "Monitor daily macro releases.",
            "reach": "all",
            "workspace_id": _OWN_WS_ID,
            "work_style": "auto",
            "reply_style": "one_answer",
        }
    )
    payload = json.loads(raw)

    assert payload["success"] is True
    assert payload["bot_id"] == _BOT_ID
    assert payload["handle"] == "macro-watch"
    assert payload["thread_id"] == _BOT_THREAD_ID
    assert payload["thread_handle"] == "director-4821"
    assert payload["chat_path"] == "/chat/t/director-4821"
    assert payload["conversation"] == {
        "thread_id": _BOT_THREAD_ID,
        "workspace_id": _HOME_WS_ID,
        "handle": "director-4821",
    }

    (card,) = world.cards_shown
    assert card["type"] == CREATE_BOT_ACTION_TYPE
    assert card["summary"] == "新建 Bot「Macro Watcher」（@macro-watch）"
    assert card["args"]["名称"] == "Macro Watcher"
    assert card["args"]["短名"] == "@macro-watch"
    assert card["args"]["工作范围"] == "全部工作区（默认派活到「Semiconductors」）"
    assert "auto" in card["args"]["分工方式"]
    assert "one_answer" in card["args"]["回复方式"]
    assert card["args"]["职责说明"] == "Monitor daily macro releases."
    # Confirmation card must never display raw workspace UUID.
    assert _OWN_WS_ID not in json.dumps(card["args"], ensure_ascii=False)
    # Channel confirmation card presentation (`resolve_channel_card_presentation`) lists every submitted field once.
    pres = cat.resolve_channel_card_presentation({"action_requests": [card]})
    for label, value in card["args"].items():
        assert f"- {label}：{value}" in pres["card_summary"]
    assert _OWN_WS_ID not in card["description"]
    assert _OWN_WS_ID not in pres["card_summary"]

    assert len(world.created_bodies) == 1
    uid, body = world.created_bodies[0]
    assert uid == OWNER_ID
    assert body.name == "Macro Watcher"
    assert body.handle == "macro-watch"
    assert body.reach == "all"
    assert body.workspace_id == _OWN_WS_ID
    assert body.settings is not None
    assert body.settings.work_style == "auto"
    assert body.settings.reply_style == "one_answer"
    assert body.settings.keeps_description is False


@pytest.mark.asyncio
async def test_custom_workspace_bot_and_empty_description_sets_keeps_description(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _BotWorld(monkeypatch, workspace_name="NVDA")
    raw, _ = await _invoke_create_bot(
        {"name": "NVDA Tracker", "handle": "nvda-bot", "reach": "workspace"},
        workspace_id=_OWN_WS_ID,
    )
    payload = json.loads(raw)
    assert payload["success"] is True

    (card,) = world.cards_shown
    assert card["args"]["工作范围"] == "仅工作区「NVDA」"
    assert "分工方式" not in card["args"]
    assert card["args"]["职责说明"] == "在对话中自动整理并维护说明"
    pres = cat.resolve_channel_card_presentation({"action_requests": [card]})
    for label, value in card["args"].items():
        assert f"- {label}：{value}" in pres["card_summary"]
    assert "分工方式" not in pres["card_summary"]

    _, body = world.created_bodies[0]
    assert body.reach == "workspace"
    assert body.workspace_id == _OWN_WS_ID
    assert body.description == ""
    assert body.settings is not None
    assert body.settings.keeps_description is True


@pytest.mark.asyncio
async def test_preset_creation_merges_plugin_defaults_and_allows_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _BotWorld(monkeypatch)
    raw, _ = await _invoke_create_bot(
        {"preset": "research-director", "handle": "my-director"},
        config=_make_config(locale="zh-CN"),
    )
    payload = json.loads(raw)
    assert payload["success"] is True
    world.load_presets.assert_called_once()

    _, body = world.created_bodies[0]
    assert body.name == "研究总监"
    assert body.handle == "my-director"
    assert body.description == "统筹所有工作区的研究与派活。"
    assert body.reach == "all"
    assert body.settings is not None
    assert body.settings.work_style == "auto"
    assert body.settings.reply_style == "one_answer"

    # English saved account locale + matching by preset handle ("@director").
    world_en = _BotWorld(monkeypatch, user_locale="en-US")
    raw_en, _ = await _invoke_create_bot(
        {"preset": "@director"},
        config=_make_config(locale="zh-CN"),
    )
    assert json.loads(raw_en)["success"] is True
    _, body_en = world_en.created_bodies[0]
    assert body_en.name == "Chief of Staff"
    assert body_en.handle == "director"


@pytest.mark.asyncio
async def test_custom_omitted_fields_delegate_defaults_to_models_and_reuse_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _BotWorld(monkeypatch)
    raw, _ = await _invoke_create_bot(
        {"name": "Plain Bot", "handle": "plain-bot", "description": "Answers cleanly."}
    )
    assert json.loads(raw)["success"] is True
    _, body = world.created_bodies[0]
    assert body.reach == "all"
    # Omitted reply_style / work_style with non-empty description keeps settings unset on BotCreateIn.
    assert body.settings is None
    (card,) = world.cards_shown
    assert "hand_off" in card["args"]["分工方式"]
    assert "messages" in card["args"]["回复方式"]
    pres = cat.resolve_channel_card_presentation({"action_requests": [card]})
    for label, value in card["args"].items():
        assert f"- {label}：{value}" in pres["card_summary"]

    # Non-existent target workspace surfaces HTTPException detail via shared _http_error_message.
    world_err = _BotWorld(
        monkeypatch,
        own_ws_error=HTTPException(
            status_code=404,
            detail={"type": "workspace_not_found", "message": "That workspace was not found."},
        ),
    )
    err_raw, _ = await _invoke_create_bot(
        {
            "name": "Missing WS Bot",
            "handle": "missing-ws",
            "description": "desc",
            "reach": "workspace",
            "workspace_id": _OWN_WS_ID,
        }
    )
    err_payload = json.loads(err_raw)
    assert err_payload["success"] is False
    assert err_payload["code"] == "workspace_not_found"
    assert err_payload["error"] == "That workspace was not found."
    assert world_err.cards_shown == []
    world_err.create_bot.assert_not_awaited()


@pytest.mark.asyncio
async def test_preset_resume_succeeds_when_request_locale_changes_between_suspend_and_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """User account locale keeps preset name/description/confirm_token identical even when
    suspend carries request locale='en-US' and web approval resume omits or changes it."""
    world = _BotWorld(monkeypatch, user_locale="en-US")
    monkeypatch.setattr(tool_mod, "hitl_confirm", real_hitl_confirm)
    asked: list[dict[str, Any]] = []
    resume_value: dict[str, Any] = {"decisions": [{"type": "reject"}]}

    def _fake_interrupt(value: dict[str, Any]) -> dict[str, Any]:
        asked.append(value["action_requests"][0])
        return resume_value

    monkeypatch.setattr(
        commands_mod, "interrupt", create_autospec(_REAL_INTERRUPT, side_effect=_fake_interrupt)
    )
    bot_input = {"preset": "research-director"}
    # Suspend turn sent with request locale='en-US'.
    first_raw, _ = await _invoke_create_bot(
        bot_input,
        config=_make_config(locale="en-US"),
    )
    assert first_raw == "未创建"
    world.create_bot.assert_not_awaited()
    card_req = asked[0]
    assert card_req["name"] == "Create Bot"
    assert card_req["args"]["Name"] == "Chief of Staff"
    pres = cat.resolve_channel_card_presentation({"action_requests": [card_req]})
    assert "- Name: Chief of Staff" in pres["card_summary"]

    _set_auth_mode(monkeypatch, "supabase")
    intr = SimpleNamespace(id=INTERRUPT_ID, value={"action_requests": [card_req]})
    _setup_checkpointer(
        monkeypatch,
        SimpleNamespace(
            config={"configurable": {"checkpoint_id": "cp-preset-locale-1"}},
            checkpoint={"channel_values": {}},
            pending_writes=[("task-1", "__interrupt__", [intr])],
        ),
    )
    approve_body = ChatRequest(
        messages=[],
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[
                    HITLDecision(type="approve", confirm_token=card_req["confirm_token"])
                ]
            )
        },
    )
    settled = await settle_resume_request(
        THREAD_ID,
        approve_body,
        principal=Principal(user_id=OWNER_ID, auth="session"),  # type: ignore[arg-type]
        raw_request=_make_raw_request(),
        thread_meta={"user_id": OWNER_ID, "workspace_owner_id": OWNER_ID},
    )
    resume_value = settled.hitl_response[INTERRUPT_ID].model_dump()
    assert not resume_value.get("scope_changed")

    # Resume turn omits locale (None) and still matches confirm_token & creates English preset.
    resumed_raw, _ = await _invoke_create_bot(
        bot_input,
        config=_make_config(locale=None),
    )
    resumed = json.loads(resumed_raw)
    assert resumed["success"] is True
    assert resumed["name"] == "Chief of Staff"
    assert resumed["handle"] == "director"
    world.create_bot.assert_awaited_once()
    _, created_body = world.created_bodies[0]
    assert created_body.name == "Chief of Staff"
    assert created_body.description == "Coordinate research and hand-offs across workspaces."


@pytest.mark.asyncio
async def test_preset_handle_taken_refuses_before_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _BotWorld(monkeypatch, existing_handles={"director"})
    raw, _ = await _invoke_create_bot({"preset": "research-director"})
    payload = json.loads(raw)
    assert payload["success"] is False
    assert payload["code"] == "handle_taken"
    assert world.cards_shown == []
    world.create_bot.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_thread_handle_falls_back_to_uuid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _BotWorld(monkeypatch, conv_handle=None)
    raw, _ = await _invoke_create_bot(
        {"name": "No Handle Bot", "handle": "no-handle", "description": "desc"}
    )
    payload = json.loads(raw)
    assert payload["success"] is True
    assert payload["thread_id"] == _BOT_THREAD_ID
    assert "thread_handle" not in payload
    assert "handle" not in payload["conversation"]
    assert payload["chat_path"] == f"/chat/t/{_BOT_THREAD_ID}"


# --- 2. End-to-end Web & DM channel confirmation resume -----------------------


@pytest.mark.asyncio
async def test_web_confirmation_card_approval_completes_create_bot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real settle_resume_request -> real hitl_confirm -> create_bot."""
    world = _BotWorld(monkeypatch)
    monkeypatch.setattr(tool_mod, "hitl_confirm", real_hitl_confirm)
    asked: list[dict[str, Any]] = []
    resume_value: dict[str, Any] = {"decisions": [{"type": "reject"}]}

    def _fake_interrupt(value: dict[str, Any]) -> dict[str, Any]:
        asked.append(value["action_requests"][0])
        return resume_value

    monkeypatch.setattr(
        commands_mod, "interrupt", create_autospec(_REAL_INTERRUPT, side_effect=_fake_interrupt)
    )
    bot_input = {"name": "Web Bot", "handle": "web-bot", "description": "Created from web."}
    first_raw, _ = await _invoke_create_bot(bot_input)
    assert first_raw == "未创建"
    world.create_bot.assert_not_awaited()
    card_req = asked[0]
    assert card_req["type"] == CREATE_BOT_ACTION_TYPE

    _set_auth_mode(monkeypatch, "supabase")
    intr = SimpleNamespace(id=INTERRUPT_ID, value={"action_requests": [card_req]})
    _setup_checkpointer(
        monkeypatch,
        SimpleNamespace(
            config={"configurable": {"checkpoint_id": "cp-web-1"}},
            checkpoint={"channel_values": {}},
            pending_writes=[("task-1", "__interrupt__", [intr])],
        ),
    )
    approve_body = ChatRequest(
        messages=[],
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[
                    HITLDecision(type="approve", confirm_token=card_req["confirm_token"])
                ]
            )
        },
    )
    settled = await settle_resume_request(
        THREAD_ID,
        approve_body,
        principal=Principal(user_id=OWNER_ID, auth="session"),  # type: ignore[arg-type]
        raw_request=_make_raw_request(),
        thread_meta={"user_id": OWNER_ID, "workspace_owner_id": OWNER_ID},
    )
    resume_value = settled.hitl_response[INTERRUPT_ID].model_dump()
    assert not resume_value.get("scope_changed")

    resumed_raw, _ = await _invoke_create_bot(bot_input)
    resumed = json.loads(resumed_raw)
    assert resumed["success"] is True
    assert resumed["handle"] == "web-bot"
    world.create_bot.assert_awaited_once()


@pytest.mark.asyncio
async def test_dm_channel_button_approval_completes_create_bot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Risk classifier + real settle_resume_request (channel_button) -> hitl_confirm -> create_bot."""
    world = _BotWorld(monkeypatch)
    monkeypatch.setattr(tool_mod, "hitl_confirm", real_hitl_confirm)
    asked: list[dict[str, Any]] = []
    resume_value: dict[str, Any] = {"decisions": [{"type": "reject"}]}

    def _fake_interrupt(value: dict[str, Any]) -> dict[str, Any]:
        asked.append(value["action_requests"][0])
        return resume_value

    monkeypatch.setattr(
        commands_mod, "interrupt", create_autospec(_REAL_INTERRUPT, side_effect=_fake_interrupt)
    )
    bot_input = {"name": "DM Bot", "handle": "dm-bot", "description": "Approved in DM."}
    first_raw, _ = await _invoke_create_bot(bot_input)
    assert first_raw == "未创建"
    card_req = asked[0]
    pres = cat.resolve_channel_card_presentation({"action_requests": [card_req]})
    for label, value in card_req["args"].items():
        assert f"- {label}：{value}" in pres["card_summary"]

    tier, action_type, reason = await cat.classify_interrupt_for_channel(
        None,
        interrupt_value={"kind": "hitl_confirm", "action_requests": [card_req]},
        pending_interrupt_count=1,
        dalton_user_id=OWNER_ID,
        origin_chat_type="dm",
        card_chat_type="dm",
        platform="feishu",
    )
    assert (tier, action_type, reason) == ("L2", CREATE_BOT_ACTION_TYPE, None)

    claim_id = str(uuid4())
    req_key = str(uuid4())
    intr = SimpleNamespace(
        id=INTERRUPT_ID,
        value={"kind": "hitl_confirm", "action_requests": [card_req]},
    )
    _setup_checkpointer(
        monkeypatch,
        SimpleNamespace(
            config={"configurable": {"checkpoint_id": "cp-dm-1"}},
            checkpoint={"channel_values": {}},
            pending_writes=[("task-1", "__interrupt__", [intr])],
        ),
    )
    claim_ctx = {
        "thread_id": THREAD_ID,
        "run_id": "run-dm-1",
        "interrupt_id": INTERRUPT_ID,
        "claim_id": claim_id,
        "request_key": req_key,
        "platform": "feishu",
        "settled_via": "channel_button",
        "settled_by_user_id": OWNER_ID,
    }
    dm_body = ChatRequest(
        messages=[],
        platform="feishu",
        request_key=req_key,
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[
                    HITLDecision(type="approve", confirm_token=card_req["confirm_token"])
                ]
            )
        },
    )
    settled = await settle_resume_request(
        THREAD_ID,
        dm_body,
        principal=Principal(user_id=OWNER_ID, auth="service"),  # type: ignore[arg-type]
        raw_request=_make_channel_request(
            {"X-Channel-Resume-Claim-Id": claim_id},
            claim_state=claim_ctx,
        ),
        thread_meta={"user_id": OWNER_ID, "workspace_owner_id": OWNER_ID},
    )
    resume_value = settled.hitl_response[INTERRUPT_ID].model_dump()
    assert not resume_value.get("scope_changed")

    resumed_raw, _ = await _invoke_create_bot(bot_input)
    resumed = json.loads(resumed_raw)
    assert resumed["success"] is True
    assert resumed["handle"] == "dm-bot"
    world.create_bot.assert_awaited_once()


# --- 3. Rejections (plain & with feedback) and token tamper -------------------


@pytest.mark.asyncio
async def test_reject_without_feedback_returns_not_created(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _BotWorld(
        monkeypatch,
        answer="reject",
        decision_message=REJECTED_WITHOUT_FEEDBACK,
    )
    raw, _ = await _invoke_create_bot(
        {"name": "Skip Bot", "handle": "skip-bot", "description": "desc"}
    )
    assert raw == "未创建"
    world.create_bot.assert_not_awaited()


@pytest.mark.asyncio
async def test_reject_with_feedback_preserves_user_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _BotWorld(
        monkeypatch,
        answer="reject",
        decision_message=REJECTED_WITH_FEEDBACK + "  把短名改成 beta-bot 再建  ",
    )
    raw, _ = await _invoke_create_bot(
        {"name": "Beta Bot", "handle": "alpha-bot", "description": "desc"}
    )
    assert raw.startswith("未创建")
    assert "把短名改成 beta-bot 再建" in raw
    assert REJECTED_WITH_FEEDBACK not in raw
    world.create_bot.assert_not_awaited()


@pytest.mark.asyncio
async def test_tampered_confirm_token_refuses_and_does_not_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _BotWorld(monkeypatch, override_token="0" * 64)
    raw, msg = await _invoke_create_bot(
        {"name": "Tamper Bot", "handle": "tamper-bot", "description": "desc"}
    )
    payload = json.loads(raw)
    assert payload["success"] is False
    assert payload["code"] == "scope_changed"
    assert msg.status == "error"
    world.create_bot.assert_not_awaited()


# --- 4. Turn boundary, colleague, feature-flag, and post-approval guards ------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("meta_label", "thread_meta"),
    [
        (
            "colleague_personal_workspace",
            {"user_id": OWNER_ID, "workspace_owner_id": "colleague-user"},
        ),
        (
            "colleague_thread_owner",
            {"user_id": "colleague-user", "workspace_owner_id": OWNER_ID},
        ),
        (
            "org_shared_workspace",
            {"user_id": "org:team-1", "workspace_owner_id": "org:team-1"},
        ),
    ],
)
async def test_colleague_or_shared_thread_refuses_before_card(
    monkeypatch: pytest.MonkeyPatch,
    meta_label: str,
    thread_meta: dict[str, Any],
) -> None:
    world = _BotWorld(monkeypatch, thread_meta=thread_meta)
    raw, _ = await _invoke_create_bot(
        {"name": "Colleague Bot", "handle": "colleague-bot", "description": "desc"}
    )
    payload = json.loads(raw)
    assert payload["success"] is False, meta_label
    assert world.cards_shown == []
    world.create_bot.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "config"),
    [
        (
            "automation_exec",
            _make_config(extra_cfg={"automation_execution_id": "exec-1"}),
        ),
        (
            "automation_retried_origin",
            _make_config(extra_cfg={"retried_origin": "automation"}),
        ),
        (
            "wakeup_turn",
            _make_config(origin="wakeup"),
        ),
        (
            "report_back_turn",
            _make_config(origin="report_back"),
        ),
        (
            "subagent_turn",
            _make_config(extra_cfg={"checkpoint_ns": "task:sub-1"}),
        ),
        (
            "token_turn",
            _make_config(extra_cfg={TURN_SENDER_TOKEN_KEY: "pat"}),
        ),
    ],
)
async def test_non_user_started_turns_refuse_before_card(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    config: dict[str, Any],
) -> None:
    world = _BotWorld(monkeypatch)
    raw, _ = await _invoke_create_bot(
        {"name": "Auto Bot", "handle": "auto-bot", "description": "desc"},
        config=config,
    )
    payload = json.loads(raw)
    assert payload["success"] is False, case
    assert "令牌发起的轮次" in payload["error"]
    assert world.cards_shown == []
    world.create_bot.assert_not_awaited()


@pytest.mark.asyncio
async def test_bots_disabled_before_or_after_approval_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world_off = _BotWorld(monkeypatch, enabled=False)
    raw_off, _ = await _invoke_create_bot(
        {"name": "Off Bot", "handle": "off-bot", "description": "desc"}
    )
    assert json.loads(raw_off)["success"] is False
    assert world_off.cards_shown == []
    world_off.create_bot.assert_not_awaited()

    # Enabled pre-card, then turned off before post-approval re-check.
    world_flip = _BotWorld(monkeypatch, enabled=[True, False])
    raw_flip, _ = await _invoke_create_bot(
        {"name": "Flip Bot", "handle": "flip-bot", "description": "desc"}
    )
    assert json.loads(raw_flip)["success"] is False
    assert len(world_flip.cards_shown) == 1
    world_flip.create_bot.assert_not_awaited()


# --- 5. Registry and card wiring invariants -----------------------------------


def test_create_bot_confirm_card_registrations() -> None:
    assert puts_card("manage_threads", {"action": "create_bot"}) is True
    assert CREATE_BOT_ACTION_TYPE in WEB_CONFIRM_ACTION_TYPES
    assert CREATE_BOT_ACTION_TYPE in cat.NOTIFY_CONFIRM_TOKEN_ACTIONS
    assert cat.CHANNEL_ACTION_DISPLAY_LABELS[CREATE_BOT_ACTION_TYPE] == {
        "zh": "新建 Bot",
        "en": "Create Bot",
    }


@pytest.mark.asyncio
async def test_create_bot_card_renders_english_and_preserves_confirm_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_input = {
        "name": "Macro Watcher",
        "handle": "macro-watch",
        "description": "Monitor daily macro releases.",
        "reach": "all",
        "workspace_id": _OWN_WS_ID,
        "work_style": "auto",
        "reply_style": "one_answer",
    }
    world_zh = _BotWorld(monkeypatch, workspace_name="Semiconductors", user_locale="zh-CN")
    await _invoke_create_bot(bot_input)
    (card_zh,) = world_zh.cards_shown

    world_en = _BotWorld(monkeypatch, workspace_name="Semiconductors", user_locale="en-US")
    await _invoke_create_bot(bot_input)
    (card_en,) = world_en.cards_shown

    assert card_en["name"] == "Create Bot"
    assert card_en["card_locale"] == "en"
    assert card_zh["card_locale"] == "zh"
    assert card_en["summary"] == 'Create Bot "Macro Watcher" (@macro-watch)'
    assert card_en["args"] == {
        "Name": "Macro Watcher",
        "Handle": "@macro-watch",
        "Scope": 'All workspaces (default hand-off: "Semiconductors")',
        "Work Style": "Let the bot decide (auto)",
        "Reply Style": "One complete reply (one_answer)",
        "Description": "Monitor daily macro releases.",
    }
    assert card_en["description"] == (
        'Review the bot settings below and confirm: Create Bot "Macro Watcher" (@macro-watch)'
    )
    pres_en = cat.resolve_channel_card_presentation({"action_requests": [card_en]})
    for label, value in card_en["args"].items():
        assert f"- {label}: {value}" in pres_en["card_summary"]
    assert card_en["confirm_token"] == card_zh["confirm_token"]


@pytest.mark.asyncio
async def test_create_bot_skips_locale_lookup_before_card_and_reuses_for_preset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Invalid bot input, taken handle, and preset with explicit name+description+taken handle never read user locale.
    world_invalid = _BotWorld(monkeypatch, existing_handles={"taken-bot"})
    raw_bad, _ = await _invoke_create_bot({"unknown": "x"})
    assert json.loads(raw_bad)["success"] is False
    raw_taken, _ = await _invoke_create_bot(
        {"name": "Dup", "handle": "taken-bot", "description": "desc"}
    )
    assert json.loads(raw_taken)["code"] == "handle_taken"
    raw_preset_taken, _ = await _invoke_create_bot(
        {
            "preset": "research-director",
            "name": "Custom Name",
            "description": "Custom Desc",
            "handle": "taken-bot",
        }
    )
    assert json.loads(raw_preset_taken)["code"] == "handle_taken"
    world_invalid.get_user.assert_not_awaited()

    # Preset creation reads user locale only once and reuses it for the card.
    world_preset = _BotWorld(monkeypatch, user_locale="en-US")
    raw_ok, _ = await _invoke_create_bot({"preset": "research-director"})
    assert json.loads(raw_ok)["success"] is True
    world_preset.get_user.assert_awaited_once_with(OWNER_ID)
