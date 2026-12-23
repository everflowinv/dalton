"""Multi-sender personal-memory isolation helpers.

Once a thread has more than one sender, every subsequent model request and
session hand-off omits personal profile, personal memory, personal workflows,
and channel settings — including when the workspace owner returns. Solo
single-sender threads remain byte-identical.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from harness.core.paths import MEMORY_INDEX_FILENAME, MEMORY_USER_DIR

_PERSONAL_UPDATE_KINDS = frozenset({"profile_changed", "memory_changed:user"})
_USER_PROFILE_TAG_RE = re.compile(r"<user_profile\b[^>]*>.*?</user_profile>", re.DOTALL)
_USER_IDENTITY_TAG_RE = re.compile(r"<user_identity\b[^>]*>(.*?)</user_identity>", re.DOTALL)
_MEMORY_TAG_RE = re.compile(r'<memory\s+path="([^"]*)"[^>]*>.*?</memory>', re.DOTALL)
_XML_SECTION_RE = re.compile(r"<[a-zA-Z][\w:-]*(?:\s[^>]*)?>")
_USER_MEMORY_PATH_SUFFIX = f"{MEMORY_USER_DIR}/{MEMORY_INDEX_FILENAME}"


def _is_user_memory_path(path: str) -> bool:
    norm = path.strip().replace("\\", "/")
    return (
        norm == "user"
        or f"/{MEMORY_USER_DIR}/" in norm
        or norm.endswith(_USER_MEMORY_PATH_SUFFIX)
        or norm.startswith(f"{MEMORY_USER_DIR}/")
    )


def strip_personal_update_text(kind: str | None, text: str, *, has_note: bool = False) -> str:
    """Return ``text`` with personal profile/memory sections removed for request-time views.

    Does not mutate persisted checkpoint or database messages.
    """
    if not text:
        return text
    if kind in _PERSONAL_UPDATE_KINDS:
        return ""
    if kind != "baseline_restated":
        return text
    stripped = _USER_PROFILE_TAG_RE.sub("", text)
    stripped = _USER_IDENTITY_TAG_RE.sub(
        lambda m: m.group(0) if "Shared workspace:" in m.group(1) else "",
        stripped,
    )
    stripped = _MEMORY_TAG_RE.sub(
        lambda m: "" if _is_user_memory_path(m.group(1)) else m.group(0),
        stripped,
    )
    if stripped == text:
        return text
    # If every restated section was personal and no note/section body remains, drop the row.
    cleaned = re.sub(r"\n{3,}", "\n\n", stripped).strip()
    if not has_note and not _XML_SECTION_RE.search(cleaned):
        return ""
    return cleaned


def is_switching_to_shared(state: Any, shared: bool) -> bool:
    """Return True iff this turn is shared/multi-sender while stored baseline is not."""
    if not shared:
        return False
    from harness.agent.middleware.runtime_context.state import STATE_BASELINE, state_get

    raw = state_get(state, STATE_BASELINE)
    return bool(isinstance(raw, Mapping) and raw and not raw.get("shared"))


def bound_thinking_ids_in_view(state: Any) -> set[str]:
    """Return IDs of Anthropic bound-thinking messages still in the compaction view."""
    from harness.agent.middleware.runtime_context.durable import messages_in_view
    from harness.agent.middleware.thinking_binding import _left_out_when_invalid

    return {
        m.id
        for m in messages_in_view(state)
        if getattr(m, "id", None) and _left_out_when_invalid(m)
    }


def switch_state_update(state: Any, *, shared: bool) -> dict[str, Any]:
    """Return the one-shot state update clearing pin & bound thinking on solo→shared switch."""
    if not is_switching_to_shared(state, shared):
        return {}
    from harness.agent.middleware.runtime_context.frozen_prompt import STATE_SYSTEM_PIN
    from harness.agent.middleware.thinking_binding import UNSENT_THINKING_KEY

    update: dict[str, Any] = {STATE_SYSTEM_PIN: {}}
    invalidated = bound_thinking_ids_in_view(state)
    if invalidated:
        update[UNSENT_THINKING_KEY] = invalidated
    return update


def claude_session_needs_reset(records: Mapping[str, Any] | None, *, shared: bool) -> bool:
    """Return True iff a live Claude Code session was not established in multi-sender mode."""
    if not shared or not records or not records.get("session_id"):
        return False
    return not bool(records.get("shared"))


def opens_new_shared_session(state: Mapping[str, Any], shared: bool) -> bool:
    """Return True iff a multi-sender Claude Code turn holds no session, so a brief opens it."""
    return shared and not (state.get("claude_session") or {}).get("session_id")


def unpinned_request(request: Any, *, shared: bool) -> Any | None:
    """Return ``request`` without the solo thread's bound thinking, or None when its pin still holds.

    Only a call between turns meets this: a turn rebuilds the baseline first.
    """
    from harness.agent.middleware.thinking_binding import without_thinking

    state = getattr(request, "state", None)
    if not is_switching_to_shared(state, shared):
        return None
    return request.override(
        messages=without_thinking(request.messages, bound_thinking_ids_in_view(state))
    )
