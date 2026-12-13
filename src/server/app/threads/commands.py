"""A thread's background commands: the Bash and ExecuteCode jobs handed off
past the tool's wait, running or ended, and the user's stop; and the live
progress of every job of the thread still followed."""

from typing import List, Optional

from fastapi import HTTPException, Query

from src.server.database.runs import command_runs as cr_db
from src.server.models.command import (
    CommandOut,
    CommandsResponse,
    CommandStatus,
    CommandStopResponse,
    ThreadProgressResponse,
)
from src.server.services import job_progress
from src.server.services.job_progress.registry import ProgressUnavailable
from src.server.services.commands import control
from src.server.dependencies.principal import ReadUserId, RunUserId
from src.server.services.shared_workspaces.access import thread_access

from ._deps import router


async def _authorize_thread_read(thread_id: str, x_user_id: str) -> None:
    # DALTON-HOOK(colleague-dispatch): allow read access to thread commands/progress for authorized readers
    from src.dalton.settings import is_dalton_supabase_auth_enabled

    if is_dalton_supabase_auth_enabled():
        from src.dalton.sharing import require_thread_access
        from src.server.database.conversation import get_thread_auth_meta
        from src.server.database.shared_workspaces import is_holder

        meta = await get_thread_auth_meta(thread_id)
        if meta is not None and is_holder(meta["user_id"]):
            await thread_access(thread_id, x_user_id, meta=meta)
        else:
            await require_thread_access(thread_id, x_user_id, channel="web", need="read")
    else:
        await thread_access(thread_id, x_user_id)


@router.get("/{thread_id}/commands", response_model=CommandsResponse)
async def list_commands(
    thread_id: str,
    x_user_id: ReadUserId,
    status: Optional[List[CommandStatus]] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
):
    """The thread's commands: every running one, then the ``limit`` newest
    started of those that ended; ``status`` (repeatable) keeps only those
    statuses."""
    await _authorize_thread_read(thread_id, x_user_id)  # DALTON-HOOK(colleague-dispatch)
    rows = await cr_db.list_for_thread(thread_id, statuses=status, limit=limit)
    return CommandsResponse(
        thread_id=thread_id, commands=[CommandOut.model_validate(r) for r in rows]
    )


@router.get(
    "/{thread_id}/progress",
    response_model=ThreadProgressResponse,
    response_model_exclude_none=True,
    responses={503: {"description": "The progress registry could not be read"}},
)
async def thread_progress(thread_id: str, x_user_id: ReadUserId):
    """Every job of the thread whose live progress is followed, running in a
    call (the main agent's or a subagent's) or handed off, with each slot's
    latest record and its age. 503 when the registry cannot be read, never
    an empty list, which a page would take as every job ended."""
    await _authorize_thread_read(thread_id, x_user_id)  # DALTON-HOOK(colleague-dispatch)
    try:
        jobs = await job_progress.thread_progress(thread_id)
    except ProgressUnavailable as e:
        raise HTTPException(status_code=503, detail="Live progress is unavailable") from e
    return ThreadProgressResponse(jobs=jobs)


@router.post(
    "/{thread_id}/commands/{command_id}/stop", response_model=CommandStopResponse
)
async def stop_thread_command(
    thread_id: str, command_id: str, x_user_id: RunUserId
):
    """Stop a running command. The agent is told at the thread's next turn.

    ``stopped`` is False for one that had already ended; the row in the
    answer says how. 404 when the command is not this thread's."""
    await thread_access(thread_id, x_user_id)
    result = await control.stop_thread_command(thread_id, command_id, by="user")
    if result.outcome == "not_found":
        raise HTTPException(status_code=404, detail="Command not found")
    return CommandStopResponse(
        stopped=result.outcome == "stopped",
        command=CommandOut.model_validate(result.row),
    )
