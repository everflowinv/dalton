"""Dalton compatibility rules for the upstream knowledge base (``kb-org``).

Keeps Dalton's publish rules (owner/creator-only thread publishing and blocking
threads or shown fork sources that touched personal email/calendar) out of the
upstream routes and services so upstream files carry only 1-3 line hooks.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from src.dalton.services.personal_integration_guard import (
    PERSONAL_INTEGRATION_NOT_PUBLISHABLE_CODE,
    PERSONAL_INTEGRATION_NOT_PUBLISHABLE_MESSAGE,
    is_thread_personal_private,
)
from src.server.database.drive.records import DriveError

THREAD_PUBLISH_OWNER_OR_CREATOR_CODE = "thread_publish_owner_or_creator_only"
THREAD_PUBLISH_OWNER_OR_CREATOR_MESSAGE = (
    "只有工作区所有者或对话发起人可以把这段对话发布到知识库。"
)


#: Whether colleagues reach thread ``t`` through its workspace's sharing switch.
SHARED_WORKSPACE_SQL = (
    "EXISTS (SELECT 1 FROM dalton_workspace_sharing dws"
    " WHERE dws.workspace_id = t.workspace_id AND dws.shared)"
)


def personal_data_publish_refusal() -> DriveError:
    return DriveError(
        "forbidden",
        PERSONAL_INTEGRATION_NOT_PUBLISHABLE_MESSAGE,
        {"code": PERSONAL_INTEGRATION_NOT_PUBLISHABLE_CODE},
    )


def require_owner_or_creator(
    caller_user_id: str,
    *,
    workspace_owner_id: str | None,
    creator_id: str | None,
) -> None:
    """Single publish-eligibility check: only workspace owner or thread creator."""
    caller = str(caller_user_id or "").strip()
    ws_owner = str(workspace_owner_id or "").strip()
    creator = str(creator_id or ws_owner).strip()
    owners = {o for o in (ws_owner, creator) if o}
    if owners and caller not in owners:
        raise DriveError(
            "forbidden",
            THREAD_PUBLISH_OWNER_OR_CREATOR_MESSAGE,
            {"code": THREAD_PUBLISH_OWNER_OR_CREATOR_CODE},
        )


async def shown_borrowed_thread_ids(
    thread: Mapping[str, Any] | None,
    reader: str,
) -> list[str]:
    """Return fork source thread IDs whose earlier turns would be shown to ``reader``."""
    metadata = (thread or {}).get("metadata")
    if not metadata:
        return []
    from src.server.services.forks.model import ForkLineage
    from src.server.services.forks.segments import last_file_shown, segment_states
    from src.server.services.forks.start import ThreadStart

    start = ThreadStart.of(ForkLineage.of(metadata))
    borrowed = start.borrowed
    if not borrowed:
        return []
    states = await segment_states(start.ancestors, reader=reader)
    segments_of = {s.thread_id: s for s in start.ancestors}
    shown: list[str] = []
    for files in borrowed:
        last = last_file_shown(
            files.first,
            files.last,
            segments_of.get(files.thread_id),
            states.get(files.thread_id),
        )
        if last is not None and files.thread_id not in shown:
            shown.append(files.thread_id)
    return shown


async def is_thread_or_shown_source_personal_private(
    thread_id: str,
    thread: Mapping[str, Any] | None,
    *,
    reader: str,
    conn: Any = None,
) -> bool:
    """True iff ``thread_id`` or any fork source shown to ``reader`` read personal data."""
    if await is_thread_personal_private(thread_id, meta=thread, conn=conn):
        return True
    for source_id in await shown_borrowed_thread_ids(thread, reader):
        if await is_thread_personal_private(source_id, conn=conn):
            return True
    return False


async def require_thread_publishable(
    caller_user_id: str,
    reached: Any,
    thread_id: str,
    thread: Mapping[str, Any],
) -> None:
    """Refuse thread publishes that violate Dalton ownership or personal-data rules."""
    caller = str(caller_user_id or "").strip()
    ws_owner = str(
        thread.get("workspace_owner_id") or getattr(reached, "owner_id", "") or ""
    ).strip()
    creator = (
        thread.get("created_by") or thread.get("user_id") or thread.get("thread_user_id")
    )
    require_owner_or_creator(caller, workspace_owner_id=ws_owner, creator_id=creator)
    if await is_thread_or_shown_source_personal_private(
        thread_id, thread, reader=caller
    ):
        raise personal_data_publish_refusal()


def check_held_threads_publishable(
    found: Mapping[str, Mapping[str, Any]],
    publisher: str,
    thread_id: str,
    shown_ids: Iterable[str],
) -> None:
    """Commit-time check inside ``knowledge._hold_threads`` using locked rows."""
    own = found.get(thread_id)
    if own is not None:
        require_owner_or_creator(
            publisher,
            workspace_owner_id=own.get("workspace_owner_id"),
            creator_id=own.get("creator_id"),
        )
    for shown in dict.fromkeys(shown_ids):
        state = found.get(shown)
        if state is not None and state.get("personal_private"):
            raise personal_data_publish_refusal()
