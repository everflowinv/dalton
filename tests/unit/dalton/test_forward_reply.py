"""Unit tests for forwarding a settled web reply to a bound channel DM (§5 step 1)."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, ToolMessage
import psycopg
import pytest

from src.dalton import settings as dalton_settings
from src.dalton import sharing as dalton_sharing
from src.dalton.app.channels_router import (
    ForwardReplyRequest,
    channels_router,
)
from src.dalton.capabilities import (
    CAPABILITY_SPECS,
    CapabilityId,
    DALTON_ROUTE_CAPABILITY_REGISTRY,
)
from src.dalton.channels import forward_reply as fr_mod
from src.dalton.database import channel_gateway as cg_db
from src.dalton.database import runs as dalton_runs_db
from src.dalton.database import weixin_multi_account as wx_db
from src.dalton.services import personal_integration_guard as pi_guard
from src.server.contracts.conversation_messages import CONVERSATION_MESSAGE, MESSAGE_TOOL
from src.server.services.history.reader import CheckpointHistoryReader
from src.server.services.history.slices import TurnSlice
from src.server.services.runs.finalization import SettledRun
from src.server.services.shared_workspaces import access as access_mod
from src.server.services.shared_workspaces.access import Access
from src.server.utils.api import get_current_user_id
from src.tools.messaging.tools import GatewayError

_ORIG_GET_META = fr_mod.get_thread_auth_meta
_ORIG_ACCESS_GET_META = access_mod.conversation_db.get_thread_auth_meta
_ORIG_THREAD_ACCESS = fr_mod.thread_access
_ORIG_GET_ATTEMPT = fr_mod.get_settled_attempt_for_response
_ORIG_OUTBOUND_BLOCKED = fr_mod.is_run_row_outbound_blocked
_ORIG_PERSONAL_ALLOWED = fr_mod.check_personal_thread_send_allowed
_ORIG_GET_INSTANCE = CheckpointHistoryReader.get_instance
_ORIG_SETTLED_RUN = fr_mod.settled_run
_ORIG_GET_APPS = fr_mod.get_user_channel_apps
_ORIG_GATEWAY_CALL = fr_mod.gateway_call
_ORIG_GET_USER_TIER = cg_db.get_user_tier
_ORIG_SHARING_TIER = dalton_sharing.get_user_tier
_ORIG_MULTIUSER_AUTH = dalton_settings.is_dalton_multiuser_auth_enabled
_ORIG_ROSTER_STATUS = cg_db.check_team_member_status_live
_ORIG_COLL_DISPATCH = cg_db.is_colleague_dispatch_enabled
_ORIG_ENSURE_WX_CFG = wx_db.ensure_and_lock_weixin_config_in_tx
_ORIG_FIND_SOURCE = cg_db._find_current_conversation_source
_ORIG_CG_GET_DB_CONNECTION = cg_db.get_db_connection
_ORIG_RUNS_GET_DB_CONNECTION = dalton_runs_db.pool.get_db_connection
_ORIG_VERIFY_EPOCH = wx_db.verify_gateway_epoch_in_tx
_ORIG_IS_PERSONAL_PRIVATE = pi_guard.is_thread_personal_private
_ORIG_RESOLVE_WX_TOKEN = wx_db.resolve_weixin_account_context_token_in_tx
_ORIG_GET_ENC_KEY = cg_db.get_encryption_key
_ORIG_CURRENT_USER_ID = get_current_user_id

USER_ID = str(uuid4())
OTHER_USER_ID = str(uuid4())
THREAD_ID = str(uuid4())
RESPONSE_ID = str(uuid4())
WORKSPACE_ID = str(uuid4())
REQUEST_ID = str(uuid4())


def _enable_channel_caps(monkeypatch: pytest.MonkeyPatch, *caps: CapabilityId) -> None:
    target = set(caps) or {
        CapabilityId.CHANNEL_GATEWAY,
        CapabilityId.CHANNEL_FEISHU,
        CapabilityId.CHANNEL_DISCORD,
        CapabilityId.CHANNEL_WEIXIN,
    }
    for cap in (
        CapabilityId.CHANNEL_GATEWAY,
        CapabilityId.CHANNEL_FEISHU,
        CapabilityId.CHANNEL_DISCORD,
        CapabilityId.CHANNEL_WEIXIN,
    ):
        monkeypatch.setenv(
            CAPABILITY_SPECS[cap].env_var,
            "true" if cap in target else "false",
        )


def _make_turn(messages: list[Any]) -> TurnSlice:
    turn = create_autospec(TurnSlice, instance=True)
    turn.messages = messages
    return turn


def _make_row(
    *,
    response_id: str = RESPONSE_ID,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "conversation_response_id": response_id,
        "conversation_thread_id": THREAD_ID,
        "turn_index": 2,
        "status": "completed",
        "metadata": metadata or {},
        "attempt_no": 1,
    }


def _patch_happy_path(
    monkeypatch: pytest.MonkeyPatch,
    *,
    messages: list[Any] | None = None,
    row: dict[str, Any] | None = None,
    apps_cfg: dict[str, Any] | None = None,
    settled: SettledRun | None = None,
    gateway_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _enable_channel_caps(monkeypatch)
    msg_list = (
        messages
        if messages is not None
        else [AIMessage(content="Hello from selected attempt")]
    )
    get_meta = create_autospec(
        _ORIG_GET_META,
        return_value={"user_id": USER_ID, "workspace_id": WORKSPACE_ID},
    )
    access_mock = create_autospec(
        _ORIG_THREAD_ACCESS,
        return_value=Access(USER_ID),
    )
    attempt_mock = create_autospec(
        _ORIG_GET_ATTEMPT,
        return_value=row if row is not None else _make_row(),
    )
    outbound_mock = create_autospec(
        _ORIG_OUTBOUND_BLOCKED,
        return_value=False,
    )
    personal_mock = create_autospec(
        _ORIG_PERSONAL_ALLOWED,
        return_value=(True, None),
    )
    reader = create_autospec(CheckpointHistoryReader, instance=True)
    reader.aget_run_turn.return_value = _make_turn(msg_list)
    get_instance = create_autospec(
        _ORIG_GET_INSTANCE,
        return_value=reader,
    )
    settled_mock = create_autospec(
        _ORIG_SETTLED_RUN,
        return_value=settled if settled is not None else SettledRun(posted_nothing=False),
    )
    apps_mock = create_autospec(
        _ORIG_GET_APPS,
        return_value=(
            apps_cfg
            if apps_cfg is not None
            else {
                "feishu": {
                    "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]}
                }
            }
        ),
    )
    gw_mock = create_autospec(
        _ORIG_GATEWAY_CALL,
        return_value=gateway_result
        if gateway_result is not None
        else {"status": "sent", "code": None},
    )

    monkeypatch.setattr(fr_mod, "get_thread_auth_meta", get_meta)
    monkeypatch.setattr(fr_mod, "thread_access", access_mock)
    monkeypatch.setattr(fr_mod, "get_settled_attempt_for_response", attempt_mock)
    monkeypatch.setattr(fr_mod, "is_run_row_outbound_blocked", outbound_mock)
    monkeypatch.setattr(fr_mod, "check_personal_thread_send_allowed", personal_mock)
    monkeypatch.setattr(CheckpointHistoryReader, "get_instance", staticmethod(get_instance))
    monkeypatch.setattr(fr_mod, "settled_run", settled_mock)
    monkeypatch.setattr(fr_mod, "get_user_channel_apps", apps_mock)
    monkeypatch.setattr(fr_mod, "gateway_call", gw_mock)
    return {
        "get_meta": get_meta,
        "thread_access": access_mock,
        "attempt": attempt_mock,
        "outbound": outbound_mock,
        "personal": personal_mock,
        "reader": reader,
        "settled": settled_mock,
        "apps": apps_mock,
        "gateway": gw_mock,
    }


def _make_client() -> TestClient:
    app = FastAPI()
    app.include_router(channels_router, prefix="/api/v1/dalton")
    app.dependency_overrides[get_current_user_id] = create_autospec(
        _ORIG_CURRENT_USER_ID, return_value=USER_ID
    )
    return TestClient(app)


def _make_autospec_db(
    *,
    execute_side_effect: Any = None,
    fetchone_side_effect: Any = None,
    fetchone_return: Any = None,
    fetchall_return: Any = None,
) -> tuple[Any, Any]:
    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False
    if execute_side_effect is not None:
        cur.execute.side_effect = execute_side_effect
    if fetchone_side_effect is not None:
        cur.fetchone.side_effect = fetchone_side_effect
    else:
        cur.fetchone.return_value = fetchone_return
    cur.fetchall.return_value = [] if fetchall_return is None else fetchall_return

    tx_cm = create_autospec(AbstractAsyncContextManager, instance=True)
    tx_cm.__aenter__.return_value = None
    tx_cm.__aexit__.return_value = False

    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.__aenter__.return_value = conn
    conn.__aexit__.return_value = False
    conn.cursor.return_value = cur
    conn.transaction.return_value = tx_cm
    return conn, cur


# ① Normal path
@pytest.mark.asyncio
async def test_forward_reply_happy_path_sends_selected_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mocks = _patch_happy_path(monkeypatch)
    status_code, body = await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="feishu",
        request_id=REQUEST_ID,
    )
    assert status_code == 200
    assert body == {"status": "sent", "code": None}
    assert mocks["thread_access"].await_count == 2
    mocks["gateway"].assert_awaited_once()
    call_args = mocks["gateway"].await_args
    assert call_args.args == ("POST", "/agent/send")
    assert call_args.kwargs["user_id"] == USER_ID
    sent = call_args.kwargs["body"]
    assert sent["thread_id"] == THREAD_ID
    assert sent["run_id"] == RESPONSE_ID
    assert sent["workspace_id"] == WORKSPACE_ID
    assert sent["target"] == "feishu:@me"
    assert sent["text"] == "Hello from selected attempt"
    assert sent["files"] == []
    assert sent["idempotency_key"].startswith("forward:")
    assert REQUEST_ID in sent["idempotency_key"]


# ② Request schema forbids body text and target
def test_request_model_has_no_text_or_target_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert set(ForwardReplyRequest.model_fields.keys()) == {
        "thread_id",
        "response_id",
        "platform",
        "request_id",
        "fresh_eyes_id",
    }
    _enable_channel_caps(monkeypatch)
    client = _make_client()
    for extra_key, extra_val in (("text", "spoofed"), ("target", "feishu:oc_group")):
        resp = client.post(
            "/api/v1/dalton/channels/forward-reply",
            json={
                "thread_id": THREAD_ID,
                "response_id": RESPONSE_ID,
                "platform": "feishu",
                "request_id": REQUEST_ID,
                extra_key: extra_val,
            },
        )
        assert resp.status_code == 422


# ③ thread_access denial (first check and second re-check before gateway)
@pytest.mark.asyncio
async def test_thread_access_denied_first_or_second_never_calls_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mocks = _patch_happy_path(monkeypatch)
    mocks["thread_access"].side_effect = HTTPException(status_code=404, detail="Thread not found")
    with pytest.raises(HTTPException) as exc1:
        await fr_mod.forward_reply_to_dm(
            user_id=USER_ID,
            thread_id=THREAD_ID,
            response_id=RESPONSE_ID,
            platform="feishu",
            request_id=REQUEST_ID,
        )
    assert exc1.value.status_code == 404
    mocks["gateway"].assert_not_awaited()

    mocks2 = _patch_happy_path(monkeypatch)
    mocks2["thread_access"].side_effect = [
        Access(USER_ID),
        HTTPException(status_code=403, detail="Forbidden"),
    ]
    with pytest.raises(HTTPException) as exc2:
        await fr_mod.forward_reply_to_dm(
            user_id=USER_ID,
            thread_id=THREAD_ID,
            response_id=RESPONSE_ID,
            platform="feishu",
            request_id=REQUEST_ID,
        )
    assert exc2.value.status_code == 403
    assert mocks2["thread_access"].await_count == 2
    mocks2["gateway"].assert_not_awaited()


# ④ Replaced attempt / missing checkpoint turn -> 409 reply_replaced
@pytest.mark.asyncio
async def test_replaced_attempt_or_missing_turn_returns_reply_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mocks = _patch_happy_path(monkeypatch)
    mocks["attempt"].return_value = None
    status_code, body = await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="feishu",
        request_id=REQUEST_ID,
    )
    assert (status_code, body) == (409, {"status": "failed", "code": "reply_replaced"})
    mocks["gateway"].assert_not_awaited()

    mocks2 = _patch_happy_path(monkeypatch)
    mocks2["reader"].aget_run_turn.return_value = None
    status_code2, body2 = await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="feishu",
        request_id=REQUEST_ID,
    )
    assert (status_code2, body2) == (409, {"status": "failed", "code": "reply_replaced"})
    mocks2["gateway"].assert_not_awaited()


# ⑤ Colleague outbound guard
@pytest.mark.asyncio
async def test_colleague_outbound_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    mocks = _patch_happy_path(monkeypatch)
    mocks["outbound"].return_value = True
    status_code, body = await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="feishu",
        request_id=REQUEST_ID,
    )
    assert (status_code, body) == (
        403,
        {"status": "failed", "code": "colleague_outbound_blocked"},
    )
    mocks["gateway"].assert_not_awaited()


# ⑥ Personal integration guard
@pytest.mark.asyncio
async def test_personal_integration_outbound_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mocks = _patch_happy_path(monkeypatch)
    mocks["personal"].return_value = (False, "denied")
    status_code, body = await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="feishu",
        request_id=REQUEST_ID,
    )
    assert (status_code, body) == (
        403,
        {"status": "failed", "code": "personal_integration_outbound_blocked"},
    )
    mocks["gateway"].assert_not_awaited()


# ⑦ posted_nothing / empty text / checkpoint read error
@pytest.mark.asyncio
async def test_empty_reply_and_read_error(monkeypatch: pytest.MonkeyPatch) -> None:
    mocks = _patch_happy_path(monkeypatch, settled=SettledRun(posted_nothing=True))
    assert await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="feishu",
        request_id=REQUEST_ID,
    ) == (409, {"status": "failed", "code": "nothing_to_forward"})
    mocks["gateway"].assert_not_awaited()

    mocks2 = _patch_happy_path(monkeypatch, messages=[AIMessage(content="   \n  ")])
    assert await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="feishu",
        request_id=REQUEST_ID,
    ) == (409, {"status": "failed", "code": "nothing_to_forward"})
    mocks2["gateway"].assert_not_awaited()

    mocks3 = _patch_happy_path(monkeypatch)
    mocks3["reader"].aget_run_turn.side_effect = RuntimeError("checkpoint down")
    assert await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="feishu",
        request_id=REQUEST_ID,
    ) == (503, {"status": "failed", "code": "reply_unavailable"})
    mocks3["gateway"].assert_not_awaited()


# ⑧ Proactive agent_messages settings (§10 item 3)
@pytest.mark.asyncio
async def test_proactive_settings_error_codes_and_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Off -> agent_messages_off
    mocks = _patch_happy_path(
        monkeypatch,
        apps_cfg={
            "feishu": {"agent_messages": {"enabled": False, "allowed": ["feishu:@me"]}}
        },
    )
    assert await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="feishu",
        request_id=REQUEST_ID,
    ) == (403, {"status": "failed", "code": "agent_messages_off"})
    mocks["gateway"].assert_not_awaited()

    # Enabled but DM not allowed -> dm_not_allowed
    mocks2 = _patch_happy_path(
        monkeypatch,
        apps_cfg={"feishu": {"agent_messages": {"enabled": True, "allowed": []}}},
    )
    assert await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="feishu",
        request_id=REQUEST_ID,
    ) == (403, {"status": "failed", "code": "dm_not_allowed"})
    mocks2["gateway"].assert_not_awaited()

    # No settings row at all -> falls back to default_app_settings (allowed)
    mocks3 = _patch_happy_path(monkeypatch)
    mocks3["apps"].return_value = None
    assert await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="feishu",
        request_id=REQUEST_ID,
    ) == (200, {"status": "sent", "code": None})
    mocks3["gateway"].assert_awaited_once()

    # Row exists, platform entry absent (e.g. just unbound) -> defer to I-6 (not_linked)
    mocks4 = _patch_happy_path(
        monkeypatch,
        apps_cfg={"discord": {"agent_messages": {"enabled": True, "allowed": ["discord:@me"]}}},
        gateway_result={"status": "failed", "code": "not_linked"},
    )
    assert await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="feishu",
        request_id=REQUEST_ID,
    ) == (200, {"status": "failed", "code": "not_linked"})
    mocks4["gateway"].assert_awaited_once()


# ⑨ partial passthrough and GatewayError mapping
@pytest.mark.asyncio
async def test_gateway_partial_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_happy_path(
        monkeypatch,
        gateway_result={"status": "partial", "code": "unavailable"},
    )
    assert await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="feishu",
        request_id=REQUEST_ID,
    ) == (200, {"status": "partial", "code": "unavailable"})

    mocks_unk = _patch_happy_path(monkeypatch)
    mocks_unk["gateway"].side_effect = GatewayError("timeout", delivered_unknown=True)
    assert await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="feishu",
        request_id=REQUEST_ID,
    ) == (200, {"status": "unknown", "code": None})

    mocks_fail = _patch_happy_path(monkeypatch)
    mocks_fail["gateway"].side_effect = GatewayError("refused", delivered_unknown=False)
    assert await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="feishu",
        request_id=REQUEST_ID,
    ) == (200, {"status": "failed", "code": None})


# ⑩ Capability disabled -> 404 & registry check
def test_capability_disabled_returns_404(monkeypatch: pytest.MonkeyPatch) -> None:
    assert (
        DALTON_ROUTE_CAPABILITY_REGISTRY[
            ("channels_router.py", "web_forward_reply_endpoint")
        ]
        == CapabilityId.CHANNEL_GATEWAY
    )
    client = _make_client()
    payload = {
        "thread_id": THREAD_ID,
        "response_id": RESPONSE_ID,
        "platform": "weixin",
        "request_id": REQUEST_ID,
    }
    _enable_channel_caps(monkeypatch, CapabilityId.CHANNEL_FEISHU)
    assert (
        client.post("/api/v1/dalton/channels/forward-reply", json=payload).status_code
        == 404
    )

    _enable_channel_caps(monkeypatch, CapabilityId.CHANNEL_GATEWAY, CapabilityId.CHANNEL_FEISHU)
    assert (
        client.post("/api/v1/dalton/channels/forward-reply", json=payload).status_code
        == 404
    )


# ⑪ Image defusing (§10 item 2)
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Alt text containing [...]
        ("![chart [v2]](/home/workspace/a.png)", r"\![chart [v2]](/home/workspace/a.png)"),
        # Path containing (...)
        ("![chart](/home/workspace/foo(1).png)", r"\![chart](/home/workspace/foo(1).png)"),
        # Angle-bracket destination
        (
            "![chart](</home/workspace/my chart.png>)",
            r"\![chart](</home/workspace/my chart.png>)",
        ),
        # HTML <img> (case-insensitive)
        ('<img src="https://x.test/a.png" alt="a">', '&lt;img src="https://x.test/a.png" alt="a">'),
        ('<IMG src="x">', '&lt;img src="x">'),
        # Fenced code blocks (``` and ~~~) keep image syntax verbatim
        (
            "before ![a](b.png)\n```markdown\n![in_fence](c.png)\n<img src=d>\n```\nafter <img src=e>",
            "before \\![a](b.png)\n```markdown\n![in_fence](c.png)\n<img src=d>\n```\nafter &lt;img src=e>",
        ),
        (
            "~~~md\n![tilde](t.png)\n<IMG src=t>\n~~~\n![outside](o.png)",
            "~~~md\n![tilde](t.png)\n<IMG src=t>\n~~~\n\\![outside](o.png)",
        ),
        # Inline backtick code spans ARE rewritten (only fenced code blocks are skipped)
        (
            "Use `![demo](a.png)` and ``<img src=x>`` here: ![real](r.png)",
            "Use `\\![demo](a.png)` and ``&lt;img src=x>`` here: \\![real](r.png)",
        ),
        # Regression: escaped backticks must not shield an image
        (
            r"Use \`foo and ![chart](a.png) and \`bar",
            r"Use \`foo and \![chart](a.png) and \`bar",
        ),
        # Regression: unmatched backtick across paragraphs must not shield an image
        (
            "intro `orphan\n\n![chart](a.png)\n\n<img src=x>",
            "intro `orphan\n\n\\![chart](a.png)\n\n&lt;img src=x>",
        ),
        # Already-escaped \![ stays escaped instead of becoming \\![
        (r"\![already](a.png)", r"\![already](a.png)"),
    ],
)
def test_defuse_images_cases(raw: str, expected: str) -> None:
    assert fr_mod.defuse_images(raw) == expected


@pytest.mark.asyncio
async def test_forward_reply_defuses_normal_and_bot_replies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    normal_md = (
        "Summary ![chart [v1]](/home/workspace/plot(1).png)\n"
        '<img src="/api/file?file=a.png">\n'
        "```\n![keep](k.png)\n```"
    )
    mocks = _patch_happy_path(monkeypatch, messages=[AIMessage(content=normal_md)])
    status_code, body = await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="feishu",
        request_id=REQUEST_ID,
    )
    assert (status_code, body) == (200, {"status": "sent", "code": None})
    sent_text = mocks["gateway"].await_args.kwargs["body"]["text"]
    assert r"\![chart [v1]](/home/workspace/plot(1).png)" in sent_text
    assert '&lt;img src="/api/file?file=a.png">' in sent_text
    assert "```\n![keep](k.png)\n```" in sent_text

    bot_call_id = "call_post_1"
    bot_messages = [
        AIMessage(
            content="",
            tool_calls=[
                {
                    "id": bot_call_id,
                    "name": MESSAGE_TOOL,
                    "args": {
                        "text": "Bot update ![cap](<private-media/x y.png>) <Img src='z'>",
                    },
                }
            ],
        ),
        ToolMessage(
            content="posted",
            tool_call_id=bot_call_id,
            artifact={"type": CONVERSATION_MESSAGE},
        ),
    ]
    mocks_bot = _patch_happy_path(monkeypatch, messages=bot_messages)
    status_code2, body2 = await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="discord",
        request_id=REQUEST_ID,
    )
    assert (status_code2, body2) == (200, {"status": "sent", "code": None})
    bot_text = mocks_bot["gateway"].await_args.kwargs["body"]["text"]
    assert r"\![cap](<private-media/x y.png>)" in bot_text
    assert "&lt;img src='z'>" in bot_text


# External member access (§10 item 5): exercise real thread_access()
@pytest.mark.asyncio
async def test_external_member_own_thread_sends_and_foreign_thread_returns_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ① Own thread -> sent and calls gateway
    mocks_own = _patch_happy_path(monkeypatch)
    own_meta = {
        "user_id": USER_ID,
        "workspace_owner_id": USER_ID,
        "workspace_id": WORKSPACE_ID,
    }
    monkeypatch.setattr(fr_mod, "thread_access", _ORIG_THREAD_ACCESS)
    monkeypatch.setattr(
        fr_mod,
        "get_thread_auth_meta",
        create_autospec(_ORIG_GET_META, return_value=own_meta),
    )
    monkeypatch.setattr(
        access_mod.conversation_db,
        "get_thread_auth_meta",
        create_autospec(_ORIG_ACCESS_GET_META, return_value=own_meta),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_multiuser_auth_enabled",
        create_autospec(_ORIG_MULTIUSER_AUTH, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(_ORIG_SHARING_TIER, return_value="external"),
    )
    status_code, body = await fr_mod.forward_reply_to_dm(
        user_id=USER_ID,
        thread_id=THREAD_ID,
        response_id=RESPONSE_ID,
        platform="feishu",
        request_id=REQUEST_ID,
    )
    assert (status_code, body) == (200, {"status": "sent", "code": None})
    mocks_own["gateway"].assert_awaited_once()

    # ② Another user's thread -> 404 and does not call gateway
    mocks_foreign = _patch_happy_path(monkeypatch)
    foreign_meta = {
        "user_id": OTHER_USER_ID,
        "workspace_owner_id": OTHER_USER_ID,
        "workspace_id": WORKSPACE_ID,
    }
    monkeypatch.setattr(fr_mod, "thread_access", _ORIG_THREAD_ACCESS)
    monkeypatch.setattr(
        fr_mod,
        "get_thread_auth_meta",
        create_autospec(_ORIG_GET_META, return_value=foreign_meta),
    )
    monkeypatch.setattr(
        access_mod.conversation_db,
        "get_thread_auth_meta",
        create_autospec(_ORIG_ACCESS_GET_META, return_value=foreign_meta),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_multiuser_auth_enabled",
        create_autospec(_ORIG_MULTIUSER_AUTH, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(_ORIG_SHARING_TIER, return_value="external"),
    )
    with pytest.raises(HTTPException) as exc:
        await fr_mod.forward_reply_to_dm(
            user_id=USER_ID,
            thread_id=THREAD_ID,
            response_id=RESPONSE_ID,
            platform="feishu",
            request_id=REQUEST_ID,
        )
    assert exc.value.status_code == 404
    mocks_foreign["gateway"].assert_not_awaited()


# Settled-attempt DB query reuses upstream settled_attempts()
@pytest.mark.asyncio
async def test_get_settled_attempt_uses_settled_attempts_sql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, cur = _make_autospec_db(fetchone_return=_make_row())

    @asynccontextmanager
    async def _get_conn(*_args: Any, **_kwargs: Any):
        yield conn

    monkeypatch.setattr(
        dalton_runs_db.pool,
        "get_db_connection",
        create_autospec(_ORIG_RUNS_GET_DB_CONNECTION, side_effect=_get_conn),
    )
    row = await dalton_runs_db.get_settled_attempt_for_response(THREAD_ID, RESPONSE_ID)
    assert row is not None
    assert row["conversation_response_id"] == RESPONSE_ID
    cur.execute.assert_awaited_once()
    sql, params = cur.execute.await_args.args
    assert "DISTINCT ON (turn_index)" in sql
    assert "status <> 'in_progress'" in sql
    assert "ORDER BY turn_index ASC, attempt_no DESC" in sql
    assert params == (THREAD_ID, RESPONSE_ID)


# I-6 Scenario C: forward: key skips current-conversation lookup
def test_is_forward_delivery_key() -> None:
    assert cg_db.is_forward_delivery_key(fr_mod.forward_delivery_key(USER_ID, REQUEST_ID))
    assert cg_db.is_forward_delivery_key("forward:abc:123")
    assert not cg_db.is_forward_delivery_key("agent:run-1:tc-1")
    assert not cg_db.is_forward_delivery_key(None)


async def _run_scenario_c_claim(
    monkeypatch: pytest.MonkeyPatch,
    *,
    platform: str,
    delivery_key: str,
    source_row: dict[str, Any],
) -> tuple[dict[str, Any], Any]:
    _enable_channel_caps(monkeypatch)
    last_sql = ""

    async def _execute(sql: str, params: tuple[Any, ...] = ()) -> None:
        nonlocal last_sql
        last_sql = " ".join(sql.split()).lower()

    async def _fetchone() -> dict[str, Any] | None:
        if "from dalton_channel_deliveries where delivery_key" in last_sql:
            return None
        if "from dalton_channel_weixin_accounts" in last_sql:
            return {
                "account_id": "wx-acc-1",
                "ilink_bot_id": "bot-1",
                "bot_generation": 1,
                "ilink_user_id": "wx-user-1",
                "platform_user_id": "wx-user-1",
                "status": "active",
            }
        if "from dalton_channel_identities" in last_sql:
            return {"platform_user_id": "fs-user-1"}
        if "from dalton_channel_user_settings" in last_sql:
            return None
        if "insert into dalton_channel_deliveries" in last_sql:
            return {"delivery_key": delivery_key, "delivery_attempt": 1}
        return None

    conn, _ = _make_autospec_db(
        execute_side_effect=_execute,
        fetchone_side_effect=_fetchone,
    )

    @asynccontextmanager
    async def _get_conn(*_args: Any, **_kwargs: Any):
        yield conn

    find_source = create_autospec(
        _ORIG_FIND_SOURCE,
        return_value=source_row,
    )
    monkeypatch.setattr(
        cg_db,
        "get_db_connection",
        create_autospec(_ORIG_CG_GET_DB_CONNECTION, side_effect=_get_conn),
    )
    monkeypatch.setattr(
        cg_db,
        "get_user_tier",
        create_autospec(_ORIG_GET_USER_TIER, return_value="internal"),
    )
    monkeypatch.setattr(
        cg_db,
        "check_team_member_status_live",
        create_autospec(_ORIG_ROSTER_STATUS, return_value="active"),
    )
    monkeypatch.setattr(
        cg_db,
        "is_colleague_dispatch_enabled",
        create_autospec(_ORIG_COLL_DISPATCH, return_value=True),
    )
    monkeypatch.setattr(
        wx_db,
        "ensure_and_lock_weixin_config_in_tx",
        create_autospec(
            _ORIG_ENSURE_WX_CFG,
            return_value={"enabled": True, "allow_external": False},
        ),
    )
    monkeypatch.setattr(
        wx_db,
        "verify_gateway_epoch_in_tx",
        create_autospec(_ORIG_VERIFY_EPOCH, return_value=None),
    )
    monkeypatch.setattr(
        cg_db,
        "get_encryption_key",
        create_autospec(_ORIG_GET_ENC_KEY, return_value="test-key-32-chars-0123456789abcd"),
    )
    monkeypatch.setattr(
        wx_db,
        "resolve_weixin_account_context_token_in_tx",
        create_autospec(_ORIG_RESOLVE_WX_TOKEN, return_value=("ctx-tok", 1, False)),
    )
    monkeypatch.setattr(
        pi_guard,
        "is_thread_personal_private",
        create_autospec(_ORIG_IS_PERSONAL_PRIVATE, return_value=False),
    )
    monkeypatch.setattr(cg_db, "_find_current_conversation_source", find_source)

    res = await cg_db.authorize_and_claim_delivery(
        delivery_key=delivery_key,
        kind="agent_send",
        user_id=USER_ID,
        thread_id=THREAD_ID,
        run_id=RESPONSE_ID,
        platform=platform,
        target=f"{platform}:@me",
        has_non_empty_text=True,
        total_chunks=1,
    )
    return res, find_source


@pytest.mark.asyncio
async def test_i6_scenario_c_forward_key_is_proactive_and_not_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    feishu_source = {
        "platform": "feishu",
        "target_address": "feishu:@me",
        "thread_scope_key": "dm:fs-user-1",
        "session_generation": 1,
        "_source_table": "inbound_events",
        "_matched_exact_run": True,
    }
    res_fwd_fs, find_fwd_fs = await _run_scenario_c_claim(
        monkeypatch,
        platform="feishu",
        delivery_key=fr_mod.forward_delivery_key(USER_ID, REQUEST_ID),
        source_row=feishu_source,
    )
    assert res_fwd_fs["claim_status"] == "claimed"
    assert res_fwd_fs["is_current"] is False
    find_fwd_fs.assert_not_awaited()

    res_norm_fs, find_norm_fs = await _run_scenario_c_claim(
        monkeypatch,
        platform="feishu",
        delivery_key=f"agent:{RESPONSE_ID}:tc-1",
        source_row=feishu_source,
    )
    assert res_norm_fs["claim_status"] == "claimed"
    assert res_norm_fs["is_current"] is True
    find_norm_fs.assert_awaited_once()

    wx_source = {
        "platform": "weixin",
        "target_address": "weixin:@me",
        "thread_scope_key": "dm:wx-user-1",
        "session_generation": 1,
        "_source_table": "inbound_events",
        "_matched_exact_run": False,
    }
    res_fwd_wx, find_fwd_wx = await _run_scenario_c_claim(
        monkeypatch,
        platform="weixin",
        delivery_key=fr_mod.forward_delivery_key(USER_ID, REQUEST_ID),
        source_row=wx_source,
    )
    assert res_fwd_wx["claim_status"] == "claimed"
    assert res_fwd_wx["is_current"] is False
    find_fwd_wx.assert_not_awaited()

    # Without the forward: prefix, the same unmatched Weixin run is blocked
    # instead of taking the proactive path.
    res_norm_wx, find_norm_wx = await _run_scenario_c_claim(
        monkeypatch,
        platform="weixin",
        delivery_key=f"agent:{RESPONSE_ID}:tc-wx-1",
        source_row=wx_source,
    )
    assert res_norm_wx["claim_status"] != "claimed" or res_norm_wx["is_current"] is True
    find_norm_wx.assert_awaited_once()
