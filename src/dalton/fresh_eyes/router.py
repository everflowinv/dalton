"""HTTP API routes for independent answers (``/api/v1/dalton/fresh-eyes``)."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
import json
import logging
import time
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from src.dalton.auth.dispatch import wrap_local_sse_stream
from src.dalton.fresh_eyes import attachments as fe_attachments
from src.dalton.fresh_eyes import runner, store, stream
from src.dalton.services.purge_fence import check_thread_not_purging_fast
from src.dalton.sharing_hooks import authorize_foreign_thread_write, authorize_thread_read
from src.server.contracts.turn_kinds import is_notification_type
from src.server.database import conversation as conv_db, pool
from src.server.database.shared_workspaces import is_holder
from src.server.handlers.chat.run_stream_reader import _stream_from_redis_log
from src.server.services.runs import restart_drain
from src.server.services.shared_workspaces.access import (
    STREAM_RECHECK_S,
    THREAD_RECHECK_S,
    ThreadWatch,
    thread_access,
    turn_access,
)
from src.server.utils.api import CurrentUserId
from src.server.utils.pg_sanitize import normalize_uuid

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/dalton/fresh-eyes", tags=["Dalton Fresh Eyes"])

# Process-local references held only for graceful shutdown drain.
# Request paths consult Postgres (drain state comes solely from restart_drain.draining()).
_LOCAL_RUNS: dict[asyncio.Task[Any], tuple[asyncio.Event, list[bool]]] = {}
_RETRY_LOCK_ATTEMPTS = 4
_RETRY_LOCK_SLEEP_S = 0.15
_DRAIN_WAIT_S = 45.0


class CreateFreshEyesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parent_thread_id: str = Field(..., min_length=1)
    parent_response_id: str = Field(..., min_length=1)
    question: str = Field(..., min_length=1)
    model_name: str = Field(..., min_length=1)
    reasoning_effort: str | None = None
    attachment_indexes: list[int] = Field(default_factory=list)


def _reject_if_draining() -> None:
    if restart_drain.draining():
        raise HTTPException(
            status_code=503,
            detail={
                "code": "server_draining",
                "message": "Server is restarting; retry shortly.",
            },
            headers={"Retry-After": "3"},
        )


async def drain_local_tasks(timeout_s: float = _DRAIN_WAIT_S) -> None:
    """Signal active local fresh-eyes runs to stop as restart-interrupted and wait up to timeout.

    On timeout, tasks are left alone (never force-cancelled here): process exit
    releases their advisory locks and read-time recovery marks them ``interrupted``.
    """
    entries = [(t, ev, flag) for t, (ev, flag) in tuple(_LOCAL_RUNS.items()) if not t.done()]
    if not entries:
        return
    for _task, ev, flag in entries:
        flag[0] = True
        ev.set()
    tasks = [t for t, _ev, _flag in entries]
    await asyncio.wait(tasks, timeout=timeout_s)


def fresh_eyes_turn_starters() -> tuple[tuple[str, Any], ...]:
    """Drain entry registered with ``restart_drain.start`` in ``lifespan.py``."""
    return (("FreshEyes", drain_local_tasks),)


def _spawn_attempt_task(**kwargs: Any) -> None:
    cancel_event = asyncio.Event()
    drain_flag = [False]
    if restart_drain.draining():
        drain_flag[0] = True
        cancel_event.set()
    kwargs.setdefault("cancel_event", cancel_event)
    kwargs.setdefault("drain_flag", drain_flag)
    task = asyncio.create_task(
        runner.run_fresh_eyes_attempt(**kwargs),
        name=f"fresh-eyes-{str(kwargs.get('fresh_eyes_id', ''))[:8]}",
    )
    _LOCAL_RUNS[task] = (cancel_event, drain_flag)
    task.add_done_callback(_LOCAL_RUNS.pop)


async def _close_lock_conn(
    conn: Any,
    fresh_eyes_id: str | None = None,
    *,
    namespace: str = store.FRESH_EYES_LOCK_NAMESPACE,
) -> None:
    try:
        if fresh_eyes_id is not None:
            await store.release_session_lock(conn, fresh_eyes_id, namespace=namespace)
    except Exception:
        pass
    finally:
        try:
            await conn.close()
        except Exception:
            pass


async def _acquire_session_lock_conn(
    fresh_eyes_id: str,
    *,
    retries: int = 1,
    namespace: str = store.FRESH_EYES_LOCK_NAMESPACE,
) -> Any:
    for attempt in range(max(1, retries)):
        conn = await pool.open_session_connection()
        try:
            if await store.try_acquire_session_lock(
                conn, fresh_eyes_id, namespace=namespace
            ):
                return conn
        except BaseException:
            await _close_lock_conn(conn)
            raise
        await _close_lock_conn(conn)
        if attempt + 1 < retries:
            await asyncio.sleep(_RETRY_LOCK_SLEEP_S)
    raise HTTPException(
        status_code=409,
        detail="Fresh eyes run is still shutting down; retry shortly.",
    )


async def _authorize_read(thread_id: str, user_id: str) -> Any:
    from src.dalton import settings as dalton_settings

    if dalton_settings.is_dalton_multiuser_auth_enabled():
        meta = await conv_db.get_thread_auth_meta(thread_id)
        if meta is not None and not is_holder(meta["user_id"]):
            await authorize_thread_read(thread_id, user_id, thread_access_fn=thread_access)
            return None
    return await thread_access(thread_id, user_id)


async def _authorize_write(thread_id: str, user_id: str) -> dict[str, Any]:
    meta = await conv_db.get_thread_auth_meta(thread_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    owner_id = meta["user_id"]
    if owner_id == user_id or is_holder(owner_id):
        await turn_access(thread_id, user_id, meta=meta)
    else:
        await authorize_foreign_thread_write(thread_id, user_id, meta)
    return meta


def _require_uuid(value: str, field_name: str) -> str:
    norm = normalize_uuid(value)
    if norm is None:
        raise HTTPException(status_code=400, detail=f"Invalid {field_name}")
    return norm


def _parse_cursor(last_event_id_query: str | None, last_event_id_header: str | None) -> int | None:
    raw = last_event_id_query if last_event_id_query is not None else last_event_id_header
    if raw is None:
        return None
    token = str(raw).strip().split("-", 1)[0]
    try:
        parsed = int(token)
        return parsed if parsed > 0 else None
    except ValueError:
        return None


def _run_end_frame(row: dict[str, Any], fid: str, attempt_id: str) -> str:
    payload = json.dumps(
        {
            "fresh_eyes_id": fid,
            "attempt_id": attempt_id,
            "status": row.get("status"),
            "reply_text": row.get("reply_text") or "",
            "error": row.get("error"),
        },
        ensure_ascii=False,
    )
    return f"event: run_end\ndata: {payload}\n\n"


class _AccessRechecker:
    """Checks ``ThreadWatch`` on shared threads and ``_authorize_read`` on Dalton multiuser threads."""

    def __init__(self, thread_id: str, user_id: str, access: Any) -> None:
        self._thread_id = thread_id
        self._user_id = user_id
        self._watch = ThreadWatch.of(thread_id, user_id, access) if access is not None else None
        self._needs_dalton_recheck = access is None
        self._checked_at = time.monotonic()

    async def ok(self, *, force: bool = False) -> bool:
        if self._watch is not None:
            return await self._watch.ok(force=force)
        if not self._needs_dalton_recheck:
            return True
        now = time.monotonic()
        if not force and now - self._checked_at < min(THREAD_RECHECK_S, STREAM_RECHECK_S):
            return True
        self._checked_at = now
        try:
            await authorize_thread_read(
                self._thread_id, self._user_id, thread_access_fn=thread_access
            )
            return True
        except HTTPException:
            return False
        except Exception:
            logger.warning(
                "[fresh_eyes] stream access recheck failed thread=%s",
                self._thread_id,
                exc_info=True,
            )
            return True


def _require_user_turn(parent_turn: dict[str, Any]) -> None:
    if is_notification_type(parent_turn.get("query_type")) or not str(parent_turn.get("question") or "").strip():
        raise HTTPException(
            status_code=400,
            detail="该回合没有可供独立回答的问题",
        )


@router.get("/options")
async def get_fresh_eyes_options_endpoint(
    user_id: CurrentUserId,
    parent_thread_id: str = Query(..., min_length=1),
    parent_response_id: str = Query(..., min_length=1),
) -> dict[str, Any]:
    tid = _require_uuid(parent_thread_id, "parent_thread_id")
    rid = _require_uuid(parent_response_id, "parent_response_id")
    await _authorize_read(tid, user_id)
    parent_turn = await store.get_parent_turn(tid, rid)
    if parent_turn is None:
        raise HTTPException(status_code=404, detail="Parent response not found")
    _require_user_turn(parent_turn)
    return {
        "question": parent_turn["question"],
        "turn_model": parent_turn["turn_model"],
        "attachments": fe_attachments.list_option_attachments(parent_turn["attachments"]),
        "claude_code_available": runner.is_fresh_eyes_claude_code_available(),
    }


@router.post("", status_code=201)
async def create_fresh_eyes_endpoint(
    body: CreateFreshEyesRequest,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _reject_if_draining()

    parent_thread_id = _require_uuid(body.parent_thread_id, "parent_thread_id")
    parent_response_id = _require_uuid(body.parent_response_id, "parent_response_id")
    question = body.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="question is required")

    await _authorize_write(parent_thread_id, user_id)
    await check_thread_not_purging_fast(parent_thread_id)

    parent_turn = await store.get_parent_turn(parent_thread_id, parent_response_id)
    if parent_turn is None:
        raise HTTPException(status_code=404, detail="Parent response not found")
    _require_user_turn(parent_turn)

    config = await runner.resolve_fresh_eyes_config(
        user_id=user_id,
        model_name=body.model_name,
        reasoning_effort=body.reasoning_effort,
    )
    effective_model = getattr(getattr(config, "llm", None), "name", None) or body.model_name.strip()
    attachment_refs = fe_attachments.resolve_selected_attachments(
        parent_turn["attachments"],
        body.attachment_indexes,
        effective_model=effective_model,
        config=config,
        sender_id=parent_turn.get("sender_id"),
    )
    cc_launcher = await runner.resolve_fresh_eyes_claude_code_launcher(
        config,
        user_id=user_id,
        model_name=effective_model,
    )
    await runner.admit_fresh_eyes(user_id, config)

    original_question = parent_turn["question"].strip()
    question_modified = question != original_question
    fresh_eyes_id = str(uuid4())
    attempt_id = str(uuid4())

    # Acquire the session advisory lock BEFORE publishing status='in_progress'.
    lock_conn = await _acquire_session_lock_conn(fresh_eyes_id, retries=1)
    try:
        _reject_if_draining()
        row = await store.create_run(
            fresh_eyes_id=fresh_eyes_id,
            parent_thread_id=parent_thread_id,
            parent_response_id=parent_response_id,
            parent_turn_index=parent_turn["turn_index"],
            user_id=user_id,
            question=question,
            question_modified=question_modified,
            model_name=effective_model,
            reasoning_effort=body.reasoning_effort,
            attempt_id=attempt_id,
            attachment_refs=attachment_refs,
        )
        _spawn_attempt_task(
            lock_conn=lock_conn,
            fresh_eyes_id=fresh_eyes_id,
            attempt_id=attempt_id,
            parent_thread_id=parent_thread_id,
            workspace_id=parent_turn["workspace_id"],
            user_id=user_id,
            question=question,
            model_name=effective_model,
            reasoning_effort=body.reasoning_effort,
            config=config,
            attachment_refs=attachment_refs,
            claude_code_launcher=cc_launcher,
        )
    except BaseException:
        await _close_lock_conn(lock_conn, fresh_eyes_id)
        raise
    return row


@router.get("")
async def list_fresh_eyes_endpoint(
    user_id: CurrentUserId,
    parent_thread_id: str = Query(..., min_length=1),
) -> dict[str, list[dict[str, Any]]]:
    tid = _require_uuid(parent_thread_id, "parent_thread_id")
    await _authorize_read(tid, user_id)
    rows = await store.list_runs_for_thread(tid)
    recovered = [await runner.recover_if_orphaned(r) for r in rows]
    return {"items": recovered}


@router.get("/{fresh_eyes_id}")
async def get_fresh_eyes_endpoint(
    fresh_eyes_id: str,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    fid = _require_uuid(fresh_eyes_id, "fresh_eyes_id")
    row = await store.get_run(fid)
    if row is None:
        raise HTTPException(status_code=404, detail="Fresh eyes run not found")
    await _authorize_read(row["parent_thread_id"], user_id)
    return await runner.recover_if_orphaned(row)


@router.get("/{fresh_eyes_id}/stream")
async def stream_fresh_eyes_endpoint(
    fresh_eyes_id: str,
    request: Request,
    user_id: CurrentUserId,
    last_event_id_query: str | None = Query(default=None, alias="last_event_id"),
    last_event_id_header: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    fid = _require_uuid(fresh_eyes_id, "fresh_eyes_id")
    row = await store.get_run(fid)
    if row is None:
        raise HTTPException(status_code=404, detail="Fresh eyes run not found")
    access = await _authorize_read(row["parent_thread_id"], user_id)
    row = await runner.recover_if_orphaned(row)
    attempt_id = str(row["current_attempt_id"])
    cursor = _parse_cursor(last_event_id_query, last_event_id_header)
    rechecker = _AccessRechecker(row["parent_thread_id"], user_id, access)

    async def _terminal_check() -> bool:
        latest = await store.get_run(fid)
        if latest is None:
            return True
        if str(latest.get("current_attempt_id")) != attempt_id:
            return True
        latest = await runner.recover_if_orphaned(latest)
        return latest.get("status") != "in_progress"

    async def _gen():
        if row["status"] != "in_progress":
            yield _run_end_frame(row, fid, attempt_id)
            return

        saw_run_end = False
        frames = _stream_from_redis_log(
            stream.stream_key(attempt_id),
            terminal_check=_terminal_check,
            last_event_id=cursor,
            close_event="run_end",
        )
        async with aclosing(frames):
            async for chunk in frames:
                if not await rechecker.ok():
                    return
                if chunk.startswith("event: run_end\n"):
                    saw_run_end = True
                yield chunk
        if not saw_run_end:
            latest = await store.get_run(fid)
            if latest is not None:
                latest = await runner.recover_if_orphaned(latest)
                if (
                    str(latest.get("current_attempt_id")) == attempt_id
                    and latest.get("status") != "in_progress"
                    and await rechecker.ok(force=True)
                ):
                    yield _run_end_frame(latest, fid, attempt_id)

    return StreamingResponse(
        wrap_local_sse_stream(_gen(), request, user_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/{fresh_eyes_id}/stop")
async def stop_fresh_eyes_endpoint(
    fresh_eyes_id: str,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    fid = _require_uuid(fresh_eyes_id, "fresh_eyes_id")
    row = await store.get_run(fid)
    if row is None:
        raise HTTPException(status_code=404, detail="Fresh eyes run not found")
    await _authorize_write(row["parent_thread_id"], user_id)

    updated = await store.request_cancel(
        fid,
        expected_attempt_id=str(row["current_attempt_id"]),
    )
    if updated is not None:
        await stream.publish_cancel(fid, str(updated["current_attempt_id"]))
        return updated
    refreshed = await store.get_run(fid)
    return refreshed if refreshed is not None else row


@router.post("/{fresh_eyes_id}/retry")
async def retry_fresh_eyes_endpoint(
    fresh_eyes_id: str,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    _reject_if_draining()
    fid = _require_uuid(fresh_eyes_id, "fresh_eyes_id")
    row = await store.get_run(fid, include_internal=True)
    if row is None:
        raise HTTPException(status_code=404, detail="Fresh eyes run not found")
    await _authorize_write(row["parent_thread_id"], user_id)
    await check_thread_not_purging_fast(row["parent_thread_id"])
    # Preserve internal storage refs before recover_if_orphaned returns a sanitized public row.
    attachment_refs = list(row.get("attachment_refs") or [])

    row = await runner.recover_if_orphaned(row)
    if row["status"] not in ("error", "interrupted", "cancelled"):
        raise HTTPException(
            status_code=409,
            detail="Only error, interrupted, or cancelled runs can be retried",
        )

    config = await runner.resolve_fresh_eyes_config(
        user_id=user_id,
        model_name=str(row["model_name"]),
        reasoning_effort=row.get("reasoning_effort"),
    )
    effective_model = getattr(getattr(config, "llm", None), "name", None) or str(row["model_name"])
    cc_launcher = await runner.resolve_fresh_eyes_claude_code_launcher(
        config,
        user_id=user_id,
        model_name=effective_model,
    )
    await runner.admit_fresh_eyes(user_id, config)

    parent_turn = await store.get_parent_turn(
        row["parent_thread_id"], row["parent_response_id"]
    )
    if parent_turn is None:
        raise HTTPException(status_code=404, detail="Parent response not found")

    # Wait briefly for a finishing previous attempt to release its session lock.
    lock_conn = await _acquire_session_lock_conn(fid, retries=_RETRY_LOCK_ATTEMPTS)
    try:
        _reject_if_draining()
        new_attempt_id = str(uuid4())
        updated = await store.start_retry_attempt(
            fid,
            new_attempt_id,
            parent_thread_id=row["parent_thread_id"],
            user_id=user_id,
        )
        if updated is None:
            raise HTTPException(
                status_code=409,
                detail="Run state changed before retry could start",
            )
        _spawn_attempt_task(
            lock_conn=lock_conn,
            fresh_eyes_id=fid,
            attempt_id=new_attempt_id,
            parent_thread_id=row["parent_thread_id"],
            workspace_id=parent_turn["workspace_id"],
            user_id=user_id,
            question=str(row["question"]),
            model_name=str(updated["model_name"]),
            reasoning_effort=updated.get("reasoning_effort"),
            config=config,
            attachment_refs=attachment_refs,
            claude_code_launcher=cc_launcher,
        )
    except BaseException:
        await _close_lock_conn(lock_conn, fid)
        raise
    return updated
