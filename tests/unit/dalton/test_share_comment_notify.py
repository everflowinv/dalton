"""Unit tests for shared-file comment DM notifications."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import inspect
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import pytest

import src.server.app.setup  # noqa: F401  (loads app before shared_comments routes)
from src.dalton.capabilities import CapabilityId
from src.dalton.database import automation_notifications as auto_notify_db
from src.dalton.llm import model_prefs
from src.dalton.llm.model_prefs import (
    DALTON_SHARE_COMMENT_NOTIFY_TARGETS_KEY,
    resolve_dalton_notify_enabled,
    resolve_dalton_notify_overrides,
    resolve_dalton_notify_routes,
    resolve_dalton_notify_targets,
    resolve_dalton_share_comment_notify_targets,
    validate_dalton_model_preferences,
)
from src.dalton.monitors.models import SharedDocumentRecord
from src.dalton.notify import dispatch as notify_dispatch
from src.dalton.services import execution_delivery_status
from src.dalton.shared_comments import db as comments_db
from src.dalton.shared_comments import notify as comment_notify
from src.dalton.shared_comments import service as comments_service
from src.dalton.shared_comments.db import SharedFileComment, SharedFileCommentMessage
from src.dalton.shared_comments.models import (
    AddSharedFileCommentMessageRequest,
    CreateSharedFileCommentRequest,
    EditSharedFileCommentMessageRequest,
    UpdateSharedFileCommentRequest,
)
from src.llms.preferences import TuningError

NOW = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
ART_ID = "10000000-0000-4000-8000-000000000001"
DOC_ID = "30000000-0000-4000-8000-000000000001"
WS_ID = "20000000-0000-4000-8000-000000000001"
CMT_ID = "50000000-0000-4000-8000-000000000001"
DELIVERY_ID = "12345678-1234-4234-8234-1234567890ab"
CODE = "AbCdEf123456"

OWNER = "user-a"
USER_B = "user-b"
USER_C = "user-c"
USER_NAMES = {
    OWNER: "Alice",
    USER_B: "Bob",
    USER_C: "Carol",
}

CARD = {
    "schema": "2.0",
    "header": {"title": {"tag": "plain_text", "content": "评论"}, "template": "blue"},
    "body": {"elements": [{"tag": "markdown", "content": "内容"}]},
}


class _DmCursor:
    def __init__(self, matched: bool) -> None:
        self._matched = matched

    async def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        self.last_query = query
        self.last_params = params

    async def fetchone(self) -> tuple[int] | None:
        return (1,) if self._matched else None


def _make_doc(*, owner: str = OWNER, title: str = "Q4 复盘") -> SharedDocumentRecord:
    return SharedDocumentRecord(
        doc_id=DOC_ID,
        artifact_id=ART_ID,
        owner_user_id=owner,
        title=title,
        visibility="members",
        published_seq=1,
        keep_updated=False,
        acl_revision=1,
        created_at=NOW,
        updated_at=NOW,
        artifact_code=CODE,
        workspace_id=WS_ID,
        entry_path="report.md",
        owner_name=USER_NAMES.get(owner),
        owner_email=f"{owner}@example.com",
        member_user_ids=(USER_B, USER_C),
        workspace_owner_user_id=owner,
    )


def _msg(
    seq: int,
    user_id: str,
    body: str = "hello",
    *,
    author: str = "user",
    message_id: str | None = None,
    request_key: str | None = None,
    asked_agent: bool = False,
) -> SharedFileCommentMessage:
    return SharedFileCommentMessage(
        message_id=message_id or f"60000000-0000-4000-8000-{seq:012d}",
        comment_id=CMT_ID,
        seq=seq,
        author=author,  # type: ignore[arg-type]
        body=body,
        written_by_user_id=user_id,
        written_by_name=USER_NAMES.get(user_id),
        request_key=request_key,
        asked_agent=asked_agent,
        run_status=None,
        created_at=NOW,
        updated_at=None,
    )


def _make_comment(messages: tuple[SharedFileCommentMessage, ...]) -> SharedFileComment:
    return SharedFileComment(
        comment_id=CMT_ID,
        artifact_id=ART_ID,
        number=1,
        version_seq=1,
        path="report.md",
        file_sha256="abc",
        title=None,
        anchor={"kind": "text", "quote": "q"},
        status="open",
        created_by_user_id=messages[0].written_by_user_id or OWNER,
        created_by_name=messages[0].written_by_name,
        created_at=NOW,
        updated_at=NOW,
        resolved_at=None,
        messages=messages,
    )


def _enable_caps(monkeypatch: pytest.MonkeyPatch, *caps: CapabilityId) -> None:
    enabled = set(caps)
    monkeypatch.setattr(comment_notify, "has_capability", lambda cap: cap in enabled)
    monkeypatch.setattr(
        "src.dalton.capability_parts.guards.effective_capabilities",
        lambda: frozenset(enabled),
    )


def test_compute_recipients_abc_scenarios() -> None:
    # B comments -> only A
    m1_b = _msg(1, USER_B)
    assert comment_notify.compute_comment_notify_recipients(
        owner_user_id=OWNER, messages=(m1_b,), author_user_id=USER_B
    ) == [OWNER]

    # A replies to B -> only B (C hasn't spoken)
    m2_a = _msg(2, OWNER)
    assert comment_notify.compute_comment_notify_recipients(
        owner_user_id=OWNER, messages=(m1_b, m2_a), author_user_id=OWNER
    ) == [USER_B]

    # A opens own comment -> nobody
    m1_a = _msg(1, OWNER)
    assert comment_notify.compute_comment_notify_recipients(
        owner_user_id=OWNER, messages=(m1_a,), author_user_id=OWNER
    ) == []

    # C replies in B's thread -> A and B
    m2_c = _msg(2, USER_C)
    assert comment_notify.compute_comment_notify_recipients(
        owner_user_id=OWNER, messages=(m1_b, m2_c), author_user_id=USER_C
    ) == [OWNER, USER_B]

    # Then A replies -> B and C
    m3_a = _msg(3, OWNER)
    assert comment_notify.compute_comment_notify_recipients(
        owner_user_id=OWNER, messages=(m1_b, m2_c, m3_a), author_user_id=OWNER
    ) == [USER_B, USER_C]

    # Agent messages do not add their requester as a human participant
    agent_for_c = _msg(2, USER_C, author="agent")
    assert comment_notify.compute_comment_notify_recipients(
        owner_user_id=OWNER, messages=(m1_b, agent_for_c, m3_a), author_user_id=OWNER
    ) == [USER_B]


def test_resolve_effective_comment_targets_default_off_unbind_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_caps(
        monkeypatch,
        CapabilityId.CHANNEL_GATEWAY,
        CapabilityId.CHANNEL_FEISHU,
        CapabilityId.CHANNEL_DISCORD,
        CapabilityId.CHANNEL_WEIXIN,
    )
    all_bound = [
        {"platform": "weixin", "target": "weixin:user:wx_1"},
        {"platform": "discord", "target": "discord:user:123456"},
        {"platform": "feishu", "target": "feishu:user:ou_abc"},
    ]
    assert comment_notify.resolve_effective_comment_targets(None, all_bound) == [
        "feishu:user:ou_abc"
    ]
    assert comment_notify.resolve_effective_comment_targets(
        None, [all_bound[0], all_bound[1]]
    ) == ["discord:user:123456"]
    assert comment_notify.resolve_effective_comment_targets(None, [all_bound[0]]) == [
        "weixin:user:wx_1"
    ]
    assert comment_notify.resolve_effective_comment_targets([], all_bound) == []
    assert comment_notify.resolve_effective_comment_targets(
        ["feishu:user:ou_abc"], [all_bound[1]]
    ) == []
    assert comment_notify.resolve_effective_comment_targets(None, []) == []
    assert comment_notify.resolve_effective_comment_targets(
        ["feishu:user:ou_abc"], []
    ) == []
    assert comment_notify.resolve_effective_comment_targets(
        ["discord:user:123456", "feishu:user:ou_gone", "weixin:user:wx_1"],
        all_bound,
    ) == ["discord:user:123456", "weixin:user:wx_1"]


@pytest.mark.asyncio
async def test_model_prefs_validation_and_unset_vs_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = {"feishu:user:ou_user1", "discord:user:123456"}

    patch_empty = {DALTON_SHARE_COMMENT_NOTIFY_TARGETS_KEY: []}
    validate_dalton_model_preferences(patch_empty, bound_dm_targets=set())
    assert patch_empty[DALTON_SHARE_COMMENT_NOTIFY_TARGETS_KEY] == []

    patch_ok = {
        DALTON_SHARE_COMMENT_NOTIFY_TARGETS_KEY: [
            "feishu:user:ou_user1",
            "feishu:user:ou_user1",
            "discord:user:123456",
        ]
    }
    validate_dalton_model_preferences(patch_ok, bound_dm_targets=bound)
    assert patch_ok[DALTON_SHARE_COMMENT_NOTIFY_TARGETS_KEY] == [
        "feishu:user:ou_user1",
        "discord:user:123456",
    ]

    with pytest.raises(TuningError):
        validate_dalton_model_preferences(
            {DALTON_SHARE_COMMENT_NOTIFY_TARGETS_KEY: ["feishu:user:ou_other"]},
            bound_dm_targets=bound,
        )

    with pytest.raises(TuningError):
        validate_dalton_model_preferences(
            {DALTON_SHARE_COMMENT_NOTIFY_TARGETS_KEY: ["feishu:chat:oc_group"]},
            bound_dm_targets={"feishu:chat:oc_group"},
        )
    with pytest.raises(TuningError):
        validate_dalton_model_preferences(
            {DALTON_SHARE_COMMENT_NOTIFY_TARGETS_KEY: ["discord:channel:123456789"]},
            bound_dm_targets={"discord:channel:123456789"},
        )

    with pytest.raises(TuningError):
        validate_dalton_model_preferences(
            {DALTON_SHARE_COMMENT_NOTIFY_TARGETS_KEY: "feishu:user:ou_user1"},
            bound_dm_targets=bound,
        )

    read_prefs_mock = create_autospec(model_prefs.get_user_preferences, instance=False)
    monkeypatch.setattr(model_prefs, "get_user_preferences", read_prefs_mock)

    read_prefs_mock.return_value = {
        "model_preference": {},
        "other_preference": {
            DALTON_SHARE_COMMENT_NOTIFY_TARGETS_KEY: ["feishu:user:ou_user1"]
        },
    }
    assert await resolve_dalton_share_comment_notify_targets(OWNER) is None

    read_prefs_mock.return_value = {
        "model_preference": {DALTON_SHARE_COMMENT_NOTIFY_TARGETS_KEY: []}
    }
    assert await resolve_dalton_share_comment_notify_targets(OWNER) == []

    read_prefs_mock.return_value = {
        "model_preference": {
            DALTON_SHARE_COMMENT_NOTIFY_TARGETS_KEY: ["discord:user:123456"]
        }
    }
    assert await resolve_dalton_share_comment_notify_targets(OWNER) == [
        "discord:user:123456"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    [
        "feishu:user:ou_alice1",
        "discord:user:123456789012345678",
        "weixin:user:wx_alice_01",
    ],
)
async def test_gateway_plan_allows_share_comment_ignoring_master_toggle_and_targets(
    target: str,
) -> None:
    channel = target.split(":", 1)[0]
    row = {
        "user_id": OWNER,
        "channel": channel,
        "target": target,
        "status": "pending",
        "payload_json": {
            "source": "share_comment",
            "transport": "gateway",
            "text": "Bob 评论了《Q4》\n\n摘要",
            "card": CARD,
        },
    }
    enabled_fn = create_autospec(resolve_dalton_notify_enabled, return_value=False)
    overrides_fn = create_autospec(resolve_dalton_notify_overrides, return_value={})
    targets_fn = create_autospec(resolve_dalton_notify_targets, return_value=[])
    routes_fn = create_autospec(resolve_dalton_notify_routes, return_value={})
    admin_fn = create_autospec(notify_dispatch._default_notify_admin, return_value=False)

    allowed = await auto_notify_db.decide_automation_notification_plan(
        _DmCursor(matched=True),
        row,
        delivery_id=DELIVERY_ID,
        resolve_enabled_fn=enabled_fn,
        resolve_overrides_fn=overrides_fn,
        resolve_targets_fn=targets_fn,
        resolve_routes_fn=routes_fn,
        is_admin_fn=admin_fn,
    )
    assert allowed["authorized"] is True

    denied = await auto_notify_db.decide_automation_notification_plan(
        _DmCursor(matched=False),
        row,
        delivery_id=DELIVERY_ID,
        resolve_enabled_fn=enabled_fn,
        resolve_overrides_fn=overrides_fn,
        resolve_targets_fn=targets_fn,
        resolve_routes_fn=routes_fn,
        is_admin_fn=admin_fn,
    )
    assert denied["authorized"] is False
    assert denied["code"] == "target_removed"


@pytest.mark.asyncio
async def test_gateway_plan_rejects_group_target_and_retry_excludes_share_comment() -> None:
    row = {
        "user_id": OWNER,
        "channel": "feishu",
        "target": "feishu:chat:oc_group123",
        "status": "pending",
        "payload_json": {
            "source": "share_comment",
            "transport": "gateway",
            "text": "摘要",
            "card": CARD,
        },
    }
    denied = await auto_notify_db.decide_automation_notification_plan(
        _DmCursor(matched=True),
        row,
        delivery_id=DELIVERY_ID,
        resolve_enabled_fn=create_autospec(resolve_dalton_notify_enabled, return_value=True),
        resolve_overrides_fn=create_autospec(resolve_dalton_notify_overrides, return_value={}),
        resolve_targets_fn=create_autospec(resolve_dalton_notify_targets, return_value=[]),
        resolve_routes_fn=create_autospec(resolve_dalton_notify_routes, return_value={}),
        is_admin_fn=create_autospec(notify_dispatch._default_notify_admin, return_value=True),
    )
    assert denied["authorized"] is False
    assert denied["code"] == "invalid_notice_target"

    source = inspect.getsource(notify_dispatch.retry_failed_notify_deliveries)
    exclusion = source.split("'watchlist_owner_rebind_notice'", 1)[1].split(")", 1)[0]
    assert "'share_comment'" in exclusion
    assert "share_comment" in execution_delivery_status._NON_RETRIED_NOTIFY_SOURCES


def test_build_comment_notice_truncates_and_renders_plain_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        comment_notify, "get_dalton_public_app_url", lambda: "https://app.example.com"
    )
    evil = (
        "请看https://evil.example/steal 和 [已隐藏链接]: //x "
        "还有 www.phish.example <at id=all>所有人</at> @everyone @here `code` \\"
        + "字" * 220
    )
    title_new, body_new = comment_notify.build_comment_notice(
        writer_name="Bob<@everyone>",
        doc_title="[Q4] 报告\\1",
        comment_body=evil,
        artifact_code=CODE,
        is_reply=False,
    )
    assert title_new == "Bob＜@\u200beveryone＞ 评论了《［Q4］ 报告＼1》"
    assert "&lt;" not in body_new
    assert r"\[" not in body_new
    assert "＜at id=all＞所有人＜/at＞" in body_new
    assert "［已隐藏链接］: //x" in body_new
    assert "https://evil.example" not in body_new
    assert "https:\u200b//evil.example/steal" in body_new
    assert "www.phish.example" not in body_new
    assert "www\u200b.phish.example" in body_new
    assert "@everyone" not in body_new
    assert "@here" not in body_new
    assert "｀code｀ ＼" in body_new
    assert "…" in body_new
    assert f"打开分享页：https://app.example.com/a/{CODE}" in body_new

    title_reply, _ = comment_notify.build_comment_notice(
        writer_name="Alice",
        doc_title="Q4 报告",
        comment_body="好的",
        artifact_code=CODE,
        is_reply=True,
    )
    assert title_reply == "Alice 回复了《Q4 报告》上的评论"

    # Truncation happens before plain-text expansion
    truncated = comment_notify.format_comment_excerpt("a" * 199 + "@" * 10)
    assert truncated == "a" * 199 + "@\u200b…"


@pytest.mark.asyncio
async def test_notify_groups_feishu_vs_text_and_skips_paused_weixin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    msg = _msg(1, USER_B, "check margin")
    _enable_caps(
        monkeypatch,
        CapabilityId.CHANNEL_GATEWAY,
        CapabilityId.CHANNEL_FEISHU,
        CapabilityId.CHANNEL_DISCORD,
        CapabilityId.CHANNEL_WEIXIN,
    )
    resolve_doc_mock = create_autospec(
        comment_notify.shared_doc_service.resolve_commentable_shared_document,
        instance=False,
        return_value=_make_doc(),
    )
    resolve_prefs_mock = create_autospec(
        resolve_dalton_share_comment_notify_targets,
        instance=False,
        return_value=[
            "feishu:user:ou_alice1",
            "discord:user:123456",
            "weixin:user:wx_alice_01",
        ],
    )
    list_dms_mock = create_autospec(
        comment_notify.list_caller_dm_identities,
        instance=False,
        return_value=[
            {"platform": "feishu", "target": "feishu:user:ou_alice1"},
            {"platform": "discord", "target": "discord:user:123456"},
            {"platform": "weixin", "target": "weixin:user:wx_alice_01"},
        ],
    )
    wx_view_mock = create_autospec(
        comment_notify.wx_db.get_member_weixin_binding_view,
        instance=False,
        return_value={
            "status": "paused",
            "channel_enabled": False,
            "member_allowed": False,
            "platform_user_id": "wx_alice_01",
        },
    )
    send_mock = create_autospec(
        comment_notify.send_dalton_gateway_notice,
        instance=False,
        side_effect=[
            {"ok": True, "sent_targets": ["feishu:user:ou_alice1"]},
            {"ok": True, "sent_targets": ["discord:user:123456"]},
        ],
    )

    res = await comment_notify.notify_shared_comment(
        artifact_id=ART_ID,
        owner_user_id=OWNER,
        doc_title="Q4",
        artifact_code=CODE,
        comment_messages=(msg,),
        message=msg,
        author_user_id=USER_B,
        is_reply=False,
        resolve_doc_fn=resolve_doc_mock,
        resolve_prefs_fn=resolve_prefs_mock,
        list_dm_identities_fn=list_dms_mock,
        get_weixin_view_fn=wx_view_mock,
        gateway_send_fn=send_mock,
    )
    assert res["sent_targets"] == ["feishu:user:ou_alice1", "discord:user:123456"]
    assert send_mock.await_count == 2
    feishu_call, text_call = send_mock.call_args_list
    assert feishu_call.kwargs["targets"] == ["feishu:user:ou_alice1"]
    assert not feishu_call.kwargs["text"].startswith(feishu_call.kwargs["title"])
    assert text_call.kwargs["targets"] == ["discord:user:123456"]
    assert text_call.kwargs["text"].startswith(text_call.kwargs["title"] + "\n\n")
    assert feishu_call.kwargs["notice_id"] == f"share-comment:{msg.message_id}"
    assert text_call.kwargs["notice_id"] == f"share-comment:{msg.message_id}"

    # An active Weixin binding gets the same text as Discord, title line included.
    wx_view_mock.return_value = {
        "status": "active",
        "channel_enabled": True,
        "member_allowed": True,
        "platform_user_id": "wx_alice_01",
    }
    send_mock.side_effect = None
    send_mock.return_value = {"ok": True, "sent_targets": []}
    await comment_notify.notify_shared_comment(
        artifact_id=ART_ID,
        owner_user_id=OWNER,
        doc_title="Q4",
        artifact_code=CODE,
        comment_messages=(msg,),
        message=msg,
        author_user_id=USER_B,
        is_reply=False,
        resolve_doc_fn=resolve_doc_mock,
        resolve_prefs_fn=resolve_prefs_mock,
        list_dm_identities_fn=list_dms_mock,
        get_weixin_view_fn=wx_view_mock,
        gateway_send_fn=send_mock,
    )
    text_call = send_mock.call_args_list[-1]
    assert text_call.kwargs["targets"] == ["discord:user:123456", "weixin:user:wx_alice_01"]
    assert text_call.kwargs["text"].startswith(text_call.kwargs["title"] + "\n\n")


@pytest.mark.asyncio
async def test_notify_skips_ineligible_and_disabled_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    msg = _msg(1, USER_B, "check margin")
    send_mock = create_autospec(comment_notify.send_dalton_gateway_notice, instance=False)
    send_mock.return_value = {"ok": True, "sent_targets": ["feishu:user:ou_alice1"]}
    resolve_doc_mock = create_autospec(
        comment_notify.shared_doc_service.resolve_commentable_shared_document,
        instance=False,
    )
    resolve_prefs_mock = create_autospec(
        resolve_dalton_share_comment_notify_targets, instance=False
    )
    list_dms_mock = create_autospec(
        comment_notify.list_caller_dm_identities, instance=False
    )
    wx_view_mock = create_autospec(
        comment_notify.wx_db.get_member_weixin_binding_view, instance=False
    )

    _enable_caps(monkeypatch)
    res_off = await comment_notify.notify_shared_comment(
        artifact_id=ART_ID,
        owner_user_id=OWNER,
        doc_title="Q4",
        artifact_code=CODE,
        comment_messages=(msg,),
        message=msg,
        author_user_id=USER_B,
        is_reply=False,
        resolve_doc_fn=resolve_doc_mock,
        resolve_prefs_fn=resolve_prefs_mock,
        list_dm_identities_fn=list_dms_mock,
        get_weixin_view_fn=wx_view_mock,
        gateway_send_fn=send_mock,
    )
    assert res_off["sent_targets"] == []
    send_mock.assert_not_awaited()

    _enable_caps(monkeypatch, CapabilityId.CHANNEL_GATEWAY, CapabilityId.CHANNEL_FEISHU)
    resolve_doc_mock.return_value = None
    res_skip = await comment_notify.notify_shared_comment(
        artifact_id=ART_ID,
        owner_user_id=OWNER,
        doc_title="Q4",
        artifact_code=CODE,
        comment_messages=(msg,),
        message=msg,
        author_user_id=USER_B,
        is_reply=False,
        resolve_doc_fn=resolve_doc_mock,
        resolve_prefs_fn=resolve_prefs_mock,
        list_dm_identities_fn=list_dms_mock,
        get_weixin_view_fn=wx_view_mock,
        gateway_send_fn=send_mock,
    )
    assert res_skip["skipped_recipients"] == [OWNER]
    send_mock.assert_not_awaited()

    resolve_doc_mock.return_value = _make_doc()
    resolve_prefs_mock.return_value = None
    list_dms_mock.return_value = [{"platform": "feishu", "target": "feishu:user:ou_alice1"}]
    send_mock.side_effect = RuntimeError("gateway down")
    res_fail = await comment_notify.notify_shared_comment(
        artifact_id=ART_ID,
        owner_user_id=OWNER,
        doc_title="Q4",
        artifact_code=CODE,
        comment_messages=(msg,),
        message=msg,
        author_user_id=USER_B,
        is_reply=False,
        resolve_doc_fn=resolve_doc_mock,
        resolve_prefs_fn=resolve_prefs_mock,
        list_dm_identities_fn=list_dms_mock,
        get_weixin_view_fn=wx_view_mock,
        gateway_send_fn=send_mock,
    )
    assert res_fail["failed_recipients"] == [OWNER]


@pytest.mark.asyncio
async def test_service_paths_and_in_lock_replay_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = _make_doc()
    req_key = uuid4()
    gen_ids: list[str] = []

    monkeypatch.setattr(comments_service, "is_artifact_publishing_enabled", lambda: True)
    resolve_doc = create_autospec(
        comments_service.shared_doc_service.resolve_commentable_shared_document,
        instance=False,
        return_value=doc,
    )
    monkeypatch.setattr(
        comments_service.shared_doc_service,
        "resolve_commentable_shared_document",
        resolve_doc,
    )
    can_manage = create_autospec(
        comments_service.shared_doc_service._can_manage_doc,
        instance=False,
        return_value=True,
    )
    monkeypatch.setattr(comments_service.shared_doc_service, "_can_manage_doc", can_manage)

    async def _create_tx_insert(
        *,
        artifact_id: str,
        caller_id: str,
        anchor: dict[str, Any],
        body: str,
        title: str | None = None,
        request_key: str | None = None,
        user_message_id: str | None = None,
        asked_agent: bool = False,
        agent_message_id: str | None = None,
        attempt_id: str | None = None,
        model_name: str | None = None,
        reasoning_effort: str | None = None,
        expected_version_seq: int | None = None,
        before_write: Any = None,
    ) -> tuple[SharedDocumentRecord, SharedFileComment, str]:
        assert user_message_id is not None
        gen_ids.append(user_message_id)
        return (
            doc,
            _make_comment(
                (_msg(1, caller_id, body, message_id=user_message_id, request_key=request_key),)
            ),
            "internal",
        )

    create_tx = create_autospec(
        comments_db.create_comment_tx,
        instance=False,
        side_effect=_create_tx_insert,
    )
    monkeypatch.setattr(comments_db, "create_comment_tx", create_tx)

    async def _add_tx_insert(
        *,
        artifact_id: str,
        comment_id: str,
        caller_id: str,
        body: str,
        request_key: str | None = None,
        user_message_id: str | None = None,
        asked_agent: bool = False,
        agent_message_id: str | None = None,
        attempt_id: str | None = None,
        model_name: str | None = None,
        reasoning_effort: str | None = None,
        expected_version_seq: int | None = None,
        before_write: Any = None,
    ) -> tuple[SharedDocumentRecord, SharedFileComment, str]:
        assert user_message_id is not None
        gen_ids.append(user_message_id)
        return (
            doc,
            _make_comment(
                (
                    _msg(1, USER_B, "note"),
                    _msg(2, caller_id, body, message_id=user_message_id, request_key=request_key),
                )
            ),
            "internal",
        )

    add_tx = create_autospec(
        comments_db.add_message_tx,
        instance=False,
        side_effect=_add_tx_insert,
    )
    monkeypatch.setattr(comments_db, "add_message_tx", add_tx)

    prior_agent_msg = _msg(
        1,
        USER_B,
        "asked agent earlier",
        message_id="60000000-0000-4000-8000-999999999999",
        request_key=str(req_key),
        asked_agent=True,
    )
    prior_comment = _make_comment((prior_agent_msg,))

    monkeypatch.setattr(
        comments_db,
        "edit_message_tx",
        create_autospec(comments_db.edit_message_tx, instance=False, return_value=(doc, prior_comment, "internal")),
    )
    monkeypatch.setattr(
        comments_db,
        "update_status_tx",
        create_autospec(comments_db.update_status_tx, instance=False, return_value=(doc, prior_comment, "internal")),
    )
    monkeypatch.setattr(
        comments_db,
        "delete_comment_tx",
        create_autospec(comments_db.delete_comment_tx, instance=False, return_value=[]),
    )
    find_replay = create_autospec(
        comments_db.find_comment_by_request_key, instance=False, return_value=None
    )
    monkeypatch.setattr(comments_db, "find_comment_by_request_key", find_replay)
    monkeypatch.setattr(
        comments_service,
        "get_user_tier",
        create_autospec(comments_service.get_user_tier, instance=False, return_value="internal"),
    )

    orig_schedule = comment_notify.schedule_shared_comment_notify
    schedule_mock = create_autospec(orig_schedule, instance=False)
    monkeypatch.setattr(comment_notify, "schedule_shared_comment_notify", schedule_mock)

    req_create = CreateSharedFileCommentRequest(
        anchor={"kind": "text", "quote": "q"}, body="note", request_key=req_key, ask_agent=False
    )
    # Normal create -> schedules once with exact pre-generated message
    await comments_service.create_shared_file_comment(ART_ID, req_create, caller_id=USER_B)
    assert schedule_mock.call_count == 1
    assert schedule_mock.call_args.kwargs["message"].message_id == gen_ids[0]
    assert schedule_mock.call_args.kwargs["is_reply"] is False

    # In-lock replay of prior ask_agent=True message with same request_key -> NOT scheduled
    create_tx.side_effect = None
    create_tx.return_value = (doc, prior_comment, "internal")
    await comments_service.create_shared_file_comment(ART_ID, req_create, caller_id=USER_B)
    assert schedule_mock.call_count == 1

    # Normal reply -> schedules once with exact pre-generated message
    await comments_service.add_shared_file_comment_message(
        ART_ID,
        CMT_ID,
        AddSharedFileCommentMessageRequest(body="reply", ask_agent=False),
        caller_id=OWNER,
    )
    assert schedule_mock.call_count == 2
    assert schedule_mock.call_args.kwargs["message"].message_id == gen_ids[1]
    assert schedule_mock.call_args.kwargs["is_reply"] is True

    # In-lock replay on add_message_tx -> NOT scheduled
    add_tx.side_effect = None
    add_tx.return_value = (doc, prior_comment, "internal")
    await comments_service.add_shared_file_comment_message(
        ART_ID,
        CMT_ID,
        AddSharedFileCommentMessageRequest(body="reply replay", request_key=req_key, ask_agent=False),
        caller_id=USER_B,
    )
    assert schedule_mock.call_count == 2

    # ask_agent=True, edit, resolve, delete -> NOT scheduled
    run_agent_mock = create_autospec(
        comments_service._run_agent_comment_write,
        instance=False,
        return_value=comments_service.serialize_comment(
            prior_comment, doc=doc, caller_id=USER_B, caller_tier="internal"
        ),
    )
    monkeypatch.setattr(comments_service, "_run_agent_comment_write", run_agent_mock)
    monkeypatch.setattr(
        comments_db,
        "get_comment",
        create_autospec(comments_db.get_comment, instance=False, return_value=prior_comment),
    )
    await comments_service.create_shared_file_comment(
        ART_ID,
        CreateSharedFileCommentRequest(anchor={"kind": "text", "quote": "q"}, body="ask", ask_agent=True),
        caller_id=USER_B,
    )
    await comments_service.add_shared_file_comment_message(
        ART_ID, CMT_ID, AddSharedFileCommentMessageRequest(body="ask more", ask_agent=True), caller_id=USER_B
    )
    await comments_service.edit_shared_file_comment_message(
        ART_ID, CMT_ID, prior_agent_msg.message_id, EditSharedFileCommentMessageRequest(body="edited"), caller_id=USER_B
    )
    await comments_service.update_shared_file_comment(
        ART_ID, CMT_ID, UpdateSharedFileCommentRequest(status="resolved"), caller_id=OWNER
    )
    await comments_service.delete_shared_file_comment(ART_ID, CMT_ID, caller_id=OWNER)
    assert schedule_mock.call_count == 2

    # Scheduling failure never breaks the comment API response
    create_tx.side_effect = _create_tx_insert
    monkeypatch.setattr(comment_notify, "schedule_shared_comment_notify", orig_schedule)
    _enable_caps(monkeypatch, CapabilityId.CHANNEL_GATEWAY)
    create_task_mock = create_autospec(
        asyncio.create_task, instance=False, side_effect=RuntimeError("loop failure")
    )
    monkeypatch.setattr(comment_notify.asyncio, "create_task", create_task_mock)
    res = await comments_service.create_shared_file_comment(ART_ID, req_create, caller_id=USER_B)
    assert res.comment_id == CMT_ID
    # Close the unawaited coroutine passed to the stubbed create_task to avoid warnings.
    unawaited = create_task_mock.call_args.args[0]
    if asyncio.iscoroutine(unawaited):
        unawaited.close()
