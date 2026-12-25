"""Business logic and single-source permission rules for shared file comments."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal
from uuid import uuid4

from fastapi import HTTPException

from src.dalton.access_tiers import get_user_tier
from src.dalton.fresh_eyes import router as fe_router
from src.dalton.fresh_eyes import runner as fe_runner
from src.dalton.monitors import shared_documents as shared_doc_service
from src.dalton.monitors.models import SharedDocumentRecord
from src.dalton.settings import is_artifact_publishing_enabled
from src.dalton.shared_comments import agent as comment_agent
from src.dalton.shared_comments import db as comments_db
from src.dalton.shared_comments import notify as comment_notify
from src.dalton.shared_comments.db import (
    SharedCommentConflict,
    SharedCommentForbidden,
    SharedCommentNotFound,
    SharedFileComment,
)
from src.dalton.shared_comments.models import (
    AddSharedFileCommentMessageRequest,
    CreateSharedFileCommentRequest,
    EditSharedFileCommentMessageRequest,
    SharedFileCommentListResponse,
    SharedFileCommentMessageResponse,
    SharedFileCommentResponse,
    UpdateSharedFileCommentRequest,
)
from src.server.app.artifacts.models import CommentAnchor
from src.server.utils.pg_sanitize import normalize_uuid


def _not_found(what: str = "Comment") -> HTTPException:
    return HTTPException(status_code=404, detail={"code": "not_found", "message": f"{what} not found"})


def _uuid_or_404(value: str, what: str = "Comment") -> str:
    normalized = normalize_uuid(value)
    if normalized is None:
        raise _not_found(what)
    return normalized


def require_publishing_enabled() -> None:
    if not is_artifact_publishing_enabled():
        raise HTTPException(
            status_code=403,
            detail={"code": "artifact_publishing_disabled"},
        )


async def _require_commentable_doc(
    artifact_id: str, viewer_id: str
) -> SharedDocumentRecord:
    doc = await shared_doc_service.resolve_commentable_shared_document(
        artifact_id, viewer_id
    )
    if doc is None:
        raise _not_found("Shared file")
    return doc


def editable_message_id(comment: SharedFileComment, caller_id: str) -> str | None:
    """Return the message id ``caller_id`` may edit on *comment*, or ``None``."""
    if comment.status != "open":
        return None
    latest_user = next(
        (m for m in reversed(comment.messages) if m.author == "user"),
        None,
    )
    if latest_user is None:
        return None
    if latest_user.written_by_user_id != caller_id:
        return None
    if latest_user.asked_agent:
        return None
    return latest_user.message_id


def check_message_edit(
    comment: SharedFileComment, message_id: str, caller_id: str
) -> None:
    """Raise 404/403/409 if ``caller_id`` may not edit ``message_id``."""
    target = next((m for m in comment.messages if m.message_id == message_id), None)
    if target is None:
        raise SharedCommentNotFound(message_id)
    if target.author != "user" or target.written_by_user_id != caller_id:
        raise SharedCommentForbidden("forbidden", "Only the author may edit this message")
    if comment.status != "open":
        raise SharedCommentConflict("comment_resolved", "Comment is resolved")
    if target.asked_agent:
        raise SharedCommentConflict(
            "comment_asked_agent",
            "Cannot edit a message that was sent to the agent",
        )
    if editable_message_id(comment, caller_id) != message_id:
        raise SharedCommentConflict(
            "not_latest_user_message",
            "Only the latest user message may be edited",
        )


def can_resolve_comment(
    comment: SharedFileComment, *, caller_id: str, is_manager: bool
) -> bool:
    return is_manager or comment.created_by_user_id == caller_id


def comment_delete_refusal(
    comment: SharedFileComment, *, caller_id: str, is_manager: bool
) -> tuple[int, str] | None:
    """Return ``(status_code, code)`` if ``caller_id`` cannot delete *comment*, else ``None``."""
    if is_manager:
        return None
    if comment.created_by_user_id != caller_id:
        return (403, "forbidden")
    has_other_reply = any(
        m.author == "agent" or m.written_by_user_id != comment.created_by_user_id
        for m in comment.messages
    )
    has_asked_agent = any(m.asked_agent for m in comment.messages)
    if has_other_reply or has_asked_agent:
        return (409, "comment_has_replies")
    return None


def can_delete_comment(
    comment: SharedFileComment, *, caller_id: str, is_manager: bool
) -> bool:
    return (
        comment_delete_refusal(comment, caller_id=caller_id, is_manager=is_manager)
        is None
    )


def serialize_comment(
    comment: SharedFileComment,
    *,
    doc: SharedDocumentRecord,
    caller_id: str,
    caller_tier: str,
) -> SharedFileCommentResponse:
    manager = shared_doc_service._can_manage_doc(doc, caller_id, caller_tier)
    agent_working = False
    messages: list[SharedFileCommentMessageResponse] = []
    for m in comment.messages:
        if m.author == "agent" and m.run_status == "in_progress":
            agent_working = True
            continue
        if m.author == "agent":
            body = (
                comment_agent.short_run_reason(m.run_status, m.run_error)
                if m.run_status in ("error", "interrupted", "cancelled")
                else m.body
            )
            messages.append(
                SharedFileCommentMessageResponse(
                    message_id=m.message_id,
                    seq=m.seq,
                    author="agent",
                    body=body,
                    sent_at=None,
                    request_key=None,
                    thread_id=None,
                    created_at=m.created_at,
                    written_by=m.written_by_user_id,
                    written_by_name=m.written_by_name,
                )
            )
        else:
            messages.append(
                SharedFileCommentMessageResponse(
                    message_id=m.message_id,
                    seq=m.seq,
                    author="user",
                    body=m.body,
                    sent_at=None,
                    request_key=m.request_key,
                    thread_id=None,
                    created_at=m.created_at,
                    written_by=m.written_by_user_id,
                    written_by_name=m.written_by_name,
                )
            )
    return SharedFileCommentResponse(
        comment_id=comment.comment_id,
        artifact_id=comment.artifact_id,
        kind="file",
        number=comment.number,
        path=comment.path,
        file_sha256=comment.file_sha256,
        title=comment.title,
        anchor=CommentAnchor.model_validate(comment.anchor),
        status=comment.status,
        delivery="note",
        thread_id=None,
        thread_title=None,
        thread_archived=False,
        created_at=comment.created_at,
        updated_at=comment.updated_at,
        resolved_at=comment.resolved_at,
        messages=messages,
        read_through=0,
        unread=0,
        version_seq=comment.version_seq,
        created_by_name=comment.created_by_name,
        can_edit_message_id=editable_message_id(comment, caller_id),
        can_resolve=can_resolve_comment(
            comment, caller_id=caller_id, is_manager=manager
        ),
        can_delete=can_delete_comment(
            comment, caller_id=caller_id, is_manager=manager
        ),
        agent_working=agent_working,
    )


def _translate_db_error(exc: Exception) -> HTTPException:
    if isinstance(exc, SharedCommentNotFound):
        return _not_found("Comment")
    if isinstance(exc, SharedCommentForbidden):
        return HTTPException(status_code=403, detail={"code": exc.code})
    if isinstance(exc, SharedCommentConflict):
        return HTTPException(status_code=409, detail={"code": exc.code})
    raise exc


async def _prepare_agent_ask(
    *,
    doc: SharedDocumentRecord,
    caller_id: str,
    model_name: str | None,
    reasoning_effort: str | None,
) -> tuple[Any, str, Any, comment_agent.PreparedCommentEntry]:
    fe_router._reject_if_draining()
    version_seq = int(doc.published_seq)
    entry_path = await comments_db.get_published_entry_path(
        doc.artifact_id, version_seq, fallback=doc.entry_path
    )
    if comment_agent.classify_entry_file(entry_path) is None:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "unsupported_file_type",
                "message": comment_agent.UNSUPPORTED_FILE_MESSAGE,
            },
        )
    config = await fe_runner.resolve_fresh_eyes_config(
        user_id=caller_id,
        model_name=model_name or "",
        reasoning_effort=reasoning_effort,
    )
    effective_model = (
        getattr(getattr(config, "llm", None), "name", None)
        or str(model_name or "").strip()
    )
    prepared = await comment_agent.validate_published_entry_for_ask(
        artifact_id=doc.artifact_id,
        version_seq=version_seq,
        entry_path=entry_path,
        effective_model=effective_model,
        config=config,
    )
    cc_launcher = await fe_runner.resolve_fresh_eyes_claude_code_launcher(
        config,
        user_id=caller_id,
        model_name=effective_model,
    )
    await fe_runner.admit_fresh_eyes(caller_id, config)
    return config, effective_model, cc_launcher, prepared


def _prior_messages_for_agent(
    comment: SharedFileComment, *, before_seq: int
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in comment.messages:
        if m.seq >= before_seq:
            continue
        if m.author == "agent" and m.run_status == "in_progress":
            continue
        out.append(
            {
                "author": m.author,
                "body": m.body,
                "written_by_name": m.written_by_name,
                "run_status": m.run_status,
                "run_error": m.run_error,
            }
        )
    return out


async def _recover_comment_orphans(comment: SharedFileComment) -> bool:
    recovered = False
    for msg in comment.messages:
        if msg.author == "agent" and msg.run_status == "in_progress":
            res = await comment_agent.recover_orphaned_comment_run(
                msg.message_id, msg.attempt_id
            )
            if res is not None and res.get("status") != "in_progress":
                recovered = True
    return recovered


async def _replay_request_key(
    *,
    artifact_id: str,
    doc: SharedDocumentRecord,
    caller_id: str,
    request_key: str,
    comment_id: str | None = None,
) -> SharedFileCommentResponse | None:
    try:
        existing = await comments_db.find_comment_by_request_key(
            artifact_id=artifact_id,
            user_id=caller_id,
            request_key=request_key,
            comment_id=comment_id,
        )
    except (SharedCommentNotFound, SharedCommentForbidden, SharedCommentConflict) as exc:
        raise _translate_db_error(exc) from None
    if existing is None:
        return None
    if await _recover_comment_orphans(existing):
        refreshed = await comments_db.get_comment(artifact_id, existing.comment_id)
        if refreshed is not None:
            existing = refreshed
    tier = await get_user_tier(caller_id)
    return serialize_comment(existing, doc=doc, caller_id=caller_id, caller_tier=tier)


async def _run_agent_comment_write(
    *,
    doc: SharedDocumentRecord,
    caller_id: str,
    question: str,
    model_name: str | None,
    reasoning_effort: str | None,
    write_tx: Callable[
        [str, str, str, int],
        Awaitable[tuple[SharedDocumentRecord, SharedFileComment, str]],
    ],
    include_history: bool,
) -> SharedFileCommentResponse:
    config, effective_model, cc_launcher, prepared = await _prepare_agent_ask(
        doc=doc,
        caller_id=caller_id,
        model_name=model_name,
        reasoning_effort=reasoning_effort,
    )
    expected_version_seq = int(prepared.entry_ref["version_seq"])
    agent_message_id = str(uuid4())
    attempt_id = str(uuid4())
    lock_conn = await comment_agent.acquire_comment_lock_conn(agent_message_id)
    spawned = False
    try:
        doc, comment, live_tier = await write_tx(
            agent_message_id,
            attempt_id,
            effective_model,
            expected_version_seq,
        )
        agent_msg = next(
            (m for m in comment.messages if m.message_id == agent_message_id),
            None,
        )
        if agent_msg is not None:
            prior = (
                _prior_messages_for_agent(comment, before_seq=agent_msg.seq - 1)
                if include_history
                else []
            )
            comment_agent.spawn_comment_agent_task(
                lock_conn=lock_conn,
                agent_message_id=agent_message_id,
                attempt_id=attempt_id,
                comment_id=comment.comment_id,
                workspace_id=doc.workspace_id or "",
                user_id=caller_id,
                question=question,
                model_name=effective_model,
                reasoning_effort=reasoning_effort,
                config=config,
                entry_ref=prepared.entry_ref,
                anchor=comment.anchor,
                prior_messages=prior,
                prepared_entry=prepared,
                claude_code_launcher=cc_launcher,
            )
            spawned = True
    except (SharedCommentNotFound, SharedCommentForbidden, SharedCommentConflict) as exc:
        raise _translate_db_error(exc) from None
    finally:
        if not spawned:
            await comment_agent.close_comment_lock_conn(lock_conn, agent_message_id)

    return serialize_comment(comment, doc=doc, caller_id=caller_id, caller_tier=live_tier)


async def list_shared_file_comments(
    artifact_id: str, *, caller_id: str
) -> SharedFileCommentListResponse:
    aid = _uuid_or_404(artifact_id, "Shared file")
    doc = await _require_commentable_doc(aid, caller_id)
    tier = await get_user_tier(caller_id)
    comments = await comments_db.list_comments(aid)

    recovered_any = False
    for comment in comments:
        if await _recover_comment_orphans(comment):
            recovered_any = True
    if recovered_any:
        comments = await comments_db.list_comments(aid)

    entry_path = await comments_db.get_published_entry_path(
        aid, int(doc.published_seq), fallback=doc.entry_path
    )
    return SharedFileCommentListResponse(
        comments=[
            serialize_comment(c, doc=doc, caller_id=caller_id, caller_tier=tier)
            for c in comments
        ],
        can_ask_agent=comment_agent.can_ask_agent_on_entry(entry_path),
        claude_code_available=fe_runner.is_fresh_eyes_claude_code_available(),
    )


async def create_shared_file_comment(
    artifact_id: str,
    body: CreateSharedFileCommentRequest,
    *,
    caller_id: str,
) -> SharedFileCommentResponse:
    require_publishing_enabled()
    aid = _uuid_or_404(artifact_id, "Shared file")
    doc = await _require_commentable_doc(aid, caller_id)
    anchor_payload = body.anchor.model_dump(exclude_none=True)
    request_key = str(body.request_key) if body.request_key is not None else None

    if request_key is not None:
        replayed = await _replay_request_key(
            artifact_id=aid,
            doc=doc,
            caller_id=caller_id,
            request_key=request_key,
        )
        if replayed is not None:
            return replayed

    if not body.ask_agent:
        user_message_id = str(uuid4())
        try:
            doc, comment, live_tier = await comments_db.create_comment_tx(
                artifact_id=aid,
                caller_id=caller_id,
                anchor=anchor_payload,
                body=body.body,
                title=body.title,
                request_key=request_key,
                user_message_id=user_message_id,
            )
        except (SharedCommentNotFound, SharedCommentForbidden, SharedCommentConflict) as exc:
            raise _translate_db_error(exc) from None
        written_msg = next(
            (m for m in comment.messages if m.message_id == user_message_id),
            None,
        )
        if written_msg is not None:
            comment_notify.schedule_shared_comment_notify(
                doc=doc,
                comment=comment,
                message=written_msg,
                author_user_id=caller_id,
                is_reply=False,
            )
        return serialize_comment(comment, doc=doc, caller_id=caller_id, caller_tier=live_tier)

    return await _run_agent_comment_write(
        doc=doc,
        caller_id=caller_id,
        question=body.body,
        model_name=body.model_name,
        reasoning_effort=body.reasoning_effort,
        include_history=False,
        write_tx=lambda agent_message_id, attempt_id, effective_model, expected_version_seq: (
            comments_db.create_comment_tx(
                artifact_id=aid,
                caller_id=caller_id,
                anchor=anchor_payload,
                body=body.body,
                title=body.title,
                request_key=request_key,
                asked_agent=True,
                agent_message_id=agent_message_id,
                attempt_id=attempt_id,
                model_name=effective_model,
                reasoning_effort=body.reasoning_effort,
                expected_version_seq=expected_version_seq,
                before_write=fe_router._reject_if_draining,
            )
        ),
    )


async def add_shared_file_comment_message(
    artifact_id: str,
    comment_id: str,
    body: AddSharedFileCommentMessageRequest,
    *,
    caller_id: str,
) -> SharedFileCommentResponse:
    require_publishing_enabled()
    aid = _uuid_or_404(artifact_id, "Shared file")
    cid = _uuid_or_404(comment_id, "Comment")
    doc = await _require_commentable_doc(aid, caller_id)
    request_key = str(body.request_key) if body.request_key is not None else None

    if request_key is not None:
        replayed = await _replay_request_key(
            artifact_id=aid,
            doc=doc,
            caller_id=caller_id,
            request_key=request_key,
            comment_id=cid,
        )
        if replayed is not None:
            return replayed

    if not body.ask_agent:
        user_message_id = str(uuid4())
        try:
            doc, comment, live_tier = await comments_db.add_message_tx(
                artifact_id=aid,
                comment_id=cid,
                caller_id=caller_id,
                body=body.body,
                request_key=request_key,
                user_message_id=user_message_id,
            )
        except (SharedCommentNotFound, SharedCommentForbidden, SharedCommentConflict) as exc:
            raise _translate_db_error(exc) from None
        written_msg = next(
            (m for m in comment.messages if m.message_id == user_message_id),
            None,
        )
        if written_msg is not None:
            comment_notify.schedule_shared_comment_notify(
                doc=doc,
                comment=comment,
                message=written_msg,
                author_user_id=caller_id,
                is_reply=True,
            )
        return serialize_comment(comment, doc=doc, caller_id=caller_id, caller_tier=live_tier)

    existing_comment = await comments_db.get_comment(aid, cid)
    if existing_comment is None:
        raise _not_found("Comment")
    for msg in existing_comment.messages:
        if msg.author == "agent" and msg.run_status == "in_progress":
            res = await comment_agent.recover_orphaned_comment_run(
                msg.message_id, msg.attempt_id
            )
            if res is None or res.get("status") == "in_progress":
                # The running reply may come from this same request sent twice.
                if request_key is not None:
                    replayed = await _replay_request_key(
                        artifact_id=aid,
                        doc=doc,
                        caller_id=caller_id,
                        request_key=request_key,
                        comment_id=cid,
                    )
                    if replayed is not None:
                        return replayed
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "agent_run_in_progress",
                        "message": "An agent reply is already in progress on this comment",
                    },
                )

    return await _run_agent_comment_write(
        doc=doc,
        caller_id=caller_id,
        question=body.body,
        model_name=body.model_name,
        reasoning_effort=body.reasoning_effort,
        include_history=True,
        write_tx=lambda agent_message_id, attempt_id, effective_model, expected_version_seq: (
            comments_db.add_message_tx(
                artifact_id=aid,
                comment_id=cid,
                caller_id=caller_id,
                body=body.body,
                request_key=request_key,
                asked_agent=True,
                agent_message_id=agent_message_id,
                attempt_id=attempt_id,
                model_name=effective_model,
                reasoning_effort=body.reasoning_effort,
                expected_version_seq=expected_version_seq,
                before_write=fe_router._reject_if_draining,
            )
        ),
    )


async def edit_shared_file_comment_message(
    artifact_id: str,
    comment_id: str,
    message_id: str,
    body: EditSharedFileCommentMessageRequest,
    *,
    caller_id: str,
) -> SharedFileCommentResponse:
    require_publishing_enabled()
    aid = _uuid_or_404(artifact_id, "Shared file")
    cid = _uuid_or_404(comment_id, "Comment")
    mid = _uuid_or_404(message_id, "Comment")
    await _require_commentable_doc(aid, caller_id)
    try:
        doc, comment, live_tier = await comments_db.edit_message_tx(
            artifact_id=aid,
            comment_id=cid,
            message_id=mid,
            caller_id=caller_id,
            body=body.body,
            check_edit=check_message_edit,
        )
    except (SharedCommentNotFound, SharedCommentForbidden, SharedCommentConflict) as exc:
        raise _translate_db_error(exc) from None
    return serialize_comment(comment, doc=doc, caller_id=caller_id, caller_tier=live_tier)


async def update_shared_file_comment(
    artifact_id: str,
    comment_id: str,
    body: UpdateSharedFileCommentRequest,
    *,
    caller_id: str,
) -> SharedFileCommentResponse:
    require_publishing_enabled()
    aid = _uuid_or_404(artifact_id, "Shared file")
    cid = _uuid_or_404(comment_id, "Comment")
    await _require_commentable_doc(aid, caller_id)
    next_status: Literal["open", "resolved"] = body.status

    def _check_resolve(
        doc: SharedDocumentRecord, comment: SharedFileComment, live_tier: str
    ) -> None:
        manager = shared_doc_service._can_manage_doc(doc, caller_id, live_tier)
        if not can_resolve_comment(comment, caller_id=caller_id, is_manager=manager):
            raise SharedCommentForbidden("forbidden", "Cannot update comment status")

    try:
        doc, comment, live_tier = await comments_db.update_status_tx(
            artifact_id=aid,
            comment_id=cid,
            caller_id=caller_id,
            status=next_status,
            check_resolve=_check_resolve,
        )
    except (SharedCommentNotFound, SharedCommentForbidden, SharedCommentConflict) as exc:
        raise _translate_db_error(exc) from None
    return serialize_comment(comment, doc=doc, caller_id=caller_id, caller_tier=live_tier)


async def delete_shared_file_comment(
    artifact_id: str,
    comment_id: str,
    *,
    caller_id: str,
) -> None:
    aid = _uuid_or_404(artifact_id, "Shared file")
    cid = _uuid_or_404(comment_id, "Comment")
    await _require_commentable_doc(aid, caller_id)

    def _check_delete(
        doc: SharedDocumentRecord, comment: SharedFileComment, live_tier: str
    ) -> None:
        manager = shared_doc_service._can_manage_doc(doc, caller_id, live_tier)
        refusal = comment_delete_refusal(
            comment, caller_id=caller_id, is_manager=manager
        )
        if refusal is None:
            return
        status_code, code = refusal
        if status_code == 403:
            raise SharedCommentForbidden(code)
        raise SharedCommentConflict(code)

    try:
        cancelled_runs = await comments_db.delete_comment_tx(
            artifact_id=aid,
            comment_id=cid,
            caller_id=caller_id,
            check_delete=_check_delete,
        )
    except (SharedCommentNotFound, SharedCommentForbidden, SharedCommentConflict) as exc:
        raise _translate_db_error(exc) from None
    if cancelled_runs:
        await comment_agent.notify_cancelled_runs(cancelled_runs)
