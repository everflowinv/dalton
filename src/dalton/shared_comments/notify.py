"""Background DM notifications for plain shared-file comments (``ask_agent=false``)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
import logging
import re
from typing import Any

from src.dalton.capabilities import CapabilityId, has_capability
from src.dalton.capability_parts.guards import is_channel_target_enabled
from src.dalton.channel_targets import PLATFORMS
from src.dalton.database import weixin_multi_account as wx_db
from src.dalton.llm.model_prefs import (
    is_valid_dalton_personal_target,
    resolve_dalton_share_comment_notify_targets,
)
from src.dalton.monitors import shared_documents as shared_doc_service
from src.dalton.monitors.models import SharedDocumentRecord
from src.dalton.notify.dispatch import send_dalton_gateway_notice
from src.dalton.services.report_delivery import list_caller_dm_identities
from src.dalton.settings import get_dalton_public_app_url
from src.dalton.shared_comments.db import SharedFileComment, SharedFileCommentMessage
from src.server.database.share_codes import share_path

logger = logging.getLogger(__name__)

SHARE_COMMENT_NOTICE_SOURCE = "share_comment"
MAX_COMMENT_EXCERPT_CHARS = 200
_PLATFORM_ORDER: dict[str, int] = {p: idx for idx, p in enumerate(PLATFORMS)}
_PLAIN_TEXT_TRANS = str.maketrans(
    {
        "<": "＜",
        ">": "＞",
        "[": "［",
        "]": "］",
        "`": "｀",
        "\\": "＼",
    }
)
_ANY_SCHEME_SEP_RE = re.compile(r"://")
_WWW_DOT_RE = re.compile(r"(?i)www\.")

_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


def _to_plain_notice_text(raw: str | None) -> str:
    """Render untrusted text safely across Feishu, Discord, and Weixin without entity escapes."""
    text = str(raw or "").translate(_PLAIN_TEXT_TRANS)
    text = text.replace("@", "@\u200b")
    text = _ANY_SCHEME_SEP_RE.sub(":\u200b//", text)
    text = _WWW_DOT_RE.sub(lambda m: m.group(0)[:-1] + "\u200b.", text)
    return text


def _is_weixin_view_usable(wx_view: Mapping[str, Any] | None) -> bool:
    if not isinstance(wx_view, Mapping):
        return False
    return (
        wx_view.get("status") == "active"
        and wx_view.get("channel_enabled") is not False
        and wx_view.get("member_allowed") is not False
        and bool(wx_view.get("platform_user_id"))
    )


def compute_comment_notify_recipients(
    *,
    owner_user_id: str | None,
    messages: Sequence[SharedFileCommentMessage],
    author_user_id: str,
) -> list[str]:
    """Return deduplicated recipients: file owner + user-authored thread participants, excluding writer."""
    writer = str(author_user_id or "").strip()
    recipients: list[str] = []
    seen: set[str] = set()

    def _add(raw_uid: str | None) -> None:
        uid = str(raw_uid or "").strip()
        if not uid or uid == writer or uid in seen:
            return
        seen.add(uid)
        recipients.append(uid)

    _add(owner_user_id)
    for msg in messages:
        if msg.author != "user":
            continue
        _add(msg.written_by_user_id)
    return recipients


def resolve_effective_comment_targets(
    preferred_targets: Sequence[str] | None,
    bound_identities: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Resolve personal DM targets for a recipient from preferences and live bound identities.

    - No bound channels -> ``[]``.
    - ``preferred_targets is None`` (never set) -> first bound channel in ``PLATFORMS`` order.
    - Explicit list (including ``[]``) -> intersection with currently bound personal DM targets.
    """
    candidates: list[tuple[int, str]] = []
    seen_bound: set[str] = set()
    for item in bound_identities:
        if not isinstance(item, Mapping):
            continue
        plat = str(item.get("platform") or "").strip().lower()
        target = str(item.get("target") or "").strip()
        if plat not in _PLATFORM_ORDER or not target or target in seen_bound:
            continue
        if not is_valid_dalton_personal_target(target):
            continue
        if not is_channel_target_enabled(target, channel=plat):
            continue
        seen_bound.add(target)
        candidates.append((_PLATFORM_ORDER[plat], target))
    if not candidates:
        return []
    candidates.sort(key=lambda pair: (pair[0], pair[1]))
    ordered_bound = [tgt for _, tgt in candidates]

    if preferred_targets is None:
        return [ordered_bound[0]]

    bound_set = set(ordered_bound)
    selected: list[str] = []
    seen_selected: set[str] = set()
    for raw in preferred_targets:
        tgt = str(raw or "").strip()
        if tgt and tgt in bound_set and tgt not in seen_selected:
            seen_selected.add(tgt)
            selected.append(tgt)
    return selected


def _clean_single_line(raw: str | None, *, max_chars: int = 80) -> str:
    cleaned = " ".join("".join(ch for ch in str(raw or "") if ch.isprintable()).split())
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip() + "…"
    return _to_plain_notice_text(cleaned)


def format_comment_excerpt(
    body: str,
    *,
    max_chars: int = MAX_COMMENT_EXCERPT_CHARS,
) -> str:
    """Truncate comment body first, then render it as safe plain text."""
    text = str(body or "").strip()
    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + "…"
    return _to_plain_notice_text(text)


def build_share_page_url(artifact_code: str | None) -> str | None:
    code = str(artifact_code or "").strip()
    if not code:
        return None
    path = share_path(code)
    base = get_dalton_public_app_url()
    return f"{base}{path}" if base else path


def build_comment_notice(
    *,
    writer_name: str | None,
    doc_title: str | None,
    comment_body: str,
    artifact_code: str | None,
    is_reply: bool,
) -> tuple[str, str]:
    writer = _clean_single_line(writer_name) or "同事"
    doc_label = _clean_single_line(doc_title) or "分享文件"
    title = (
        f"{writer} 回复了《{doc_label}》上的评论"
        if is_reply
        else f"{writer} 评论了《{doc_label}》"
    )
    excerpt = format_comment_excerpt(comment_body)
    url = build_share_page_url(artifact_code)
    body = f"{excerpt}\n\n打开分享页：{url}" if url else excerpt
    return title, body


async def notify_shared_comment(
    *,
    artifact_id: str,
    owner_user_id: str,
    doc_title: str | None,
    artifact_code: str | None,
    comment_messages: Sequence[SharedFileCommentMessage],
    message: SharedFileCommentMessage,
    author_user_id: str,
    is_reply: bool,
    resolve_doc_fn: Callable[[str, str], Awaitable[SharedDocumentRecord | None]] | None = None,
    resolve_prefs_fn: Callable[[str | None], Awaitable[list[str] | None]] | None = None,
    list_dm_identities_fn: Callable[[str], Awaitable[list[dict[str, Any]]]] | None = None,
    get_weixin_view_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    gateway_send_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Send share-comment DM notices to eligible participants; never raises."""
    summary: dict[str, Any] = {
        "sent_targets": [],
        "skipped_recipients": [],
        "failed_recipients": [],
    }
    try:
        if not has_capability(CapabilityId.CHANNEL_GATEWAY):
            return summary

        relevant_messages = [m for m in comment_messages if m.seq <= message.seq]
        recipients = compute_comment_notify_recipients(
            owner_user_id=owner_user_id,
            messages=relevant_messages,
            author_user_id=author_user_id,
        )
        if not recipients:
            return summary

        eff_resolve_doc = resolve_doc_fn or shared_doc_service.resolve_commentable_shared_document
        eff_resolve_prefs = resolve_prefs_fn or resolve_dalton_share_comment_notify_targets
        eff_list_dms = list_dm_identities_fn or list_caller_dm_identities
        eff_wx_view = get_weixin_view_fn or wx_db.get_member_weixin_binding_view
        eff_send = gateway_send_fn or send_dalton_gateway_notice

        title, text = build_comment_notice(
            writer_name=message.written_by_name,
            doc_title=doc_title,
            comment_body=message.body,
            artifact_code=artifact_code,
            is_reply=is_reply,
        )
        notice_id = f"share-comment:{message.message_id}"

        for recipient_id in recipients:
            try:
                accessible = await eff_resolve_doc(artifact_id, recipient_id)
                if accessible is None:
                    summary["skipped_recipients"].append(recipient_id)
                    continue
                preferred = await eff_resolve_prefs(recipient_id)
                if preferred is not None and not preferred:
                    summary["skipped_recipients"].append(recipient_id)
                    continue
                identities = await eff_list_dms(recipient_id)
                if any(
                    str(item.get("platform") or "").strip().lower() == "weixin"
                    for item in identities
                    if isinstance(item, Mapping)
                ):
                    wx_view = await eff_wx_view(user_id=recipient_id)
                    if not _is_weixin_view_usable(wx_view):
                        identities = [
                            item
                            for item in identities
                            if not (
                                isinstance(item, Mapping)
                                and str(item.get("platform") or "").strip().lower() == "weixin"
                            )
                        ]
                targets = resolve_effective_comment_targets(preferred, identities)
                if not targets:
                    summary["skipped_recipients"].append(recipient_id)
                    continue
                feishu_targets = [t for t in targets if t.startswith("feishu:")]
                text_targets = [t for t in targets if not t.startswith("feishu:")]
                groups: list[tuple[list[str], str]] = []
                if feishu_targets:
                    groups.append((feishu_targets, text))
                if text_targets:
                    # Discord and Weixin send ``text`` only, so prepend the title line.
                    groups.append((text_targets, f"{title}\n\n{text}"))
                for group_targets, group_text in groups:
                    res = await eff_send(
                        source=SHARE_COMMENT_NOTICE_SOURCE,
                        user_id=recipient_id,
                        targets=group_targets,
                        title=title,
                        text=group_text,
                        notice_id=notice_id,
                        template="blue",
                    )
                    if isinstance(res, Mapping):
                        sent = [str(t) for t in res.get("sent_targets") or [] if t]
                        summary["sent_targets"].extend(sent)
            except Exception:
                logger.warning(
                    "[SHARE_COMMENT_NOTIFY] failed for message_id=%s recipient=%s",
                    message.message_id,
                    recipient_id,
                    exc_info=True,
                )
                summary["failed_recipients"].append(recipient_id)
    except Exception:
        logger.warning(
            "[SHARE_COMMENT_NOTIFY] unexpected error for message_id=%s",
            getattr(message, "message_id", None),
            exc_info=True,
        )
    return summary


def schedule_shared_comment_notify(
    *,
    doc: SharedDocumentRecord,
    comment: SharedFileComment,
    message: SharedFileCommentMessage,
    author_user_id: str,
    is_reply: bool,
) -> None:
    """Fire-and-forget notification after a plain comment transaction commits."""
    try:
        if not has_capability(CapabilityId.CHANNEL_GATEWAY):
            return
        task = asyncio.create_task(
            notify_shared_comment(
                artifact_id=doc.artifact_id,
                owner_user_id=doc.owner_user_id,
                doc_title=doc.title,
                artifact_code=doc.artifact_code,
                comment_messages=comment.messages,
                message=message,
                author_user_id=author_user_id,
                is_reply=is_reply,
            )
        )
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)
    except Exception:
        logger.warning(
            "[SHARE_COMMENT_NOTIFY] failed to schedule task for comment_id=%s",
            comment.comment_id,
            exc_info=True,
        )
