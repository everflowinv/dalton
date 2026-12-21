"""Extract untargeted main-lane ``send_message`` text for sandbox image capture.

Reuses the shared ``MESSAGE_TOOL`` / ``marks_post`` contract from
``src.server.contracts.conversation_messages`` without importing heavy
``src.server`` modules (such as ``committed.py``, which pulls in DB pools).
All helpers are strictly read-only and never mutate messages or ``tool_calls``.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from typing import Any

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.config import get_config

from src.server.contracts.conversation_messages import MESSAGE_TOOL, marks_post


def _is_main_lane() -> bool:
    """True unless the active LangGraph runnable belongs to a ``task:`` subagent."""
    try:
        configurable = (get_config().get("configurable") or {})
    except RuntimeError:
        return True
    checkpoint_ns = str(configurable.get("checkpoint_ns") or "")
    return not checkpoint_ns.split("|", 1)[0].startswith("task:")


def _untargeted_send_message_texts(
    message: AIMessage,
    *,
    rejected_call_ids: frozenset[str] = frozenset(),
) -> list[str]:
    """Return text payloads of untargeted ``MESSAGE_TOOL`` calls on ``message``.

    Matches the untargeted-post selection rule in
    ``src.server.services.history.committed._posts``: only non-blank string
    ``text`` with blank/absent ``target``. Calls whose matching ``ToolMessage``
    result is present without ``marks_post(artifact)`` are excluded.
    """
    tool_calls = getattr(message, "tool_calls", None) or ()
    texts: list[str] = []
    for call in tool_calls:
        if not isinstance(call, Mapping) or call.get("name") != MESSAGE_TOOL:
            continue
        call_id = call.get("id")
        if isinstance(call_id, str) and call_id in rejected_call_ids:
            continue
        args = call.get("args")
        if not isinstance(args, Mapping):
            continue
        text = args.get("text")
        target = args.get("target")
        if (
            isinstance(text, str)
            and text.strip()
            and not (isinstance(target, str) and target.strip())
        ):
            texts.append(text)
    return texts


def iter_send_message_text_segments(messages: Iterable[Any]) -> Iterator[str]:
    """Yield untargeted main-lane ``MESSAGE_TOOL`` text segments across ``messages``.

    When a call's ``ToolMessage`` is present in ``messages``, it is yielded only
    if ``marks_post(artifact)`` holds; calls without a result yet (model-time
    capture and single-message tracking) are included so capture runs in time.
    """
    if not _is_main_lane():
        return
    items = list(messages)
    rejected_call_ids = frozenset(
        m.tool_call_id
        for m in items
        if isinstance(m, ToolMessage)
        and isinstance(m.tool_call_id, str)
        and not marks_post(getattr(m, "artifact", None))
    )
    for message in items:
        if not isinstance(message, AIMessage):
            continue
        yield from _untargeted_send_message_texts(
            message,
            rejected_call_ids=rejected_call_ids,
        )
