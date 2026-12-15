"""Thread-handle helpers for server-side tools and ``computer-cli-tokens-off`` wording.

Keeps handle resolution and CLI-off copy overrides in ``src/dalton`` so upstream
files only carry 1–3 line ``DALTON-HOOK(computer-cli-tokens-off)`` calls while
preserving exact upstream wording whenever ``computer_cli_tokens`` is enabled.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from langchain_core.tools import BaseTool
from langgraph.types import Command

_DELEGATE_UPSTREAM_HANDLE_CLAUSE = "which thread_id and `la` take"
_DELEGATE_CLI_OFF_HANDLE_CLAUSE = (
    "which thread_id, `agent_output`, and `manage_threads` take"
)


async def resolve_thread_ref(
    user_id: str,
    thread_id: str,
    tool_call_id: str,
    *,
    not_found_error: str = "thread not found or not owned by user",
) -> str | Command:
    """Resolve a thread UUID or handle for server-side thread tools.

    Delegates to :func:`src.server.services.thread_handles.thread_id_of` (which
    passes valid UUIDs through normalized and resolves handles via
    ``thread_handles.resolve``). Returns the resolved UUID string, or an
    ``error_command(not_found_error, tool_call_id)`` when empty, unknown, or
    ambiguous.
    """
    from src.server.services import thread_handles
    from src.tools.secretary._commands import error_command

    text = (thread_id or "").strip()
    if not text:
        return error_command(not_found_error, tool_call_id)
    resolved = await thread_handles.thread_id_of(user_id, text)
    if resolved is None:
        return error_command(not_found_error, tool_call_id)
    return resolved


def placeholder_note(upstream_note: str) -> str:
    """Placeholder-handle note for Chief of Staff hand-off results."""
    from src.dalton.settings import is_computer_cli_tokens_enabled

    if is_computer_cli_tokens_enabled():
        return upstream_note
    return (
        "a placeholder: this thread's handle changes once it has a title, and "
        'thread_id stays the same. `manage_threads(action="list")` shows each '
        "thread's handle and thread_id."
    )


def unknown_handle_message(ref: object, upstream_message: str) -> str:
    """Neutral unknown-handle error wording (read by analysts and Chief of Staff)."""
    from src.dalton.settings import is_computer_cli_tokens_enabled

    if is_computer_cli_tokens_enabled():
        return upstream_message
    return (
        f'No thread has the handle "{ref}"; '
        "use a handle or thread id from the thread list."
    )


def messaged_before_note(thread: str, upstream_template: str) -> str:
    """Chief of Staff report-back tail hint when an analyst worked past its last message."""
    from src.dalton.settings import is_computer_cli_tokens_enabled

    if is_computer_cli_tokens_enabled():
        return upstream_template.format(thread=thread)
    return (
        " It last messaged you before more work, so its result may not be in that "
        f'message; read it with `agent_output(thread_id="{thread}")`.'
    )


def forked_from_line(kept: int, source: str, upstream_line: str) -> str:
    """Neutral fork-source banner inside thread output (read across roles/HTTP)."""
    from src.dalton.settings import is_computer_cli_tokens_enabled

    if is_computer_cli_tokens_enabled():
        return upstream_line
    return (
        f"[This chat carries on from the first {kept} turns of chat "
        f"{source}, which it was forked from, and holds only its own "
        f"turns after them; any turns of {source} after its first {kept} are not "
        "part of this one.]"
    )


def chief_of_staff_tools(tools: Sequence[BaseTool]) -> tuple[BaseTool, ...]:
    """Return Chief of Staff tools with ``delegate_to_analyst`` handle wording gated on CLI tokens."""
    from src.dalton.settings import is_computer_cli_tokens_enabled

    if is_computer_cli_tokens_enabled():
        return tuple(tools)
    adjusted: list[Any] = []
    for item in tools:
        desc = getattr(item, "description", None)
        if (
            getattr(item, "name", None) == "delegate_to_analyst"
            and isinstance(desc, str)
            and _DELEGATE_UPSTREAM_HANDLE_CLAUSE in desc
        ):
            adjusted.append(
                item.model_copy(
                    update={
                        "description": desc.replace(
                            _DELEGATE_UPSTREAM_HANDLE_CLAUSE,
                            _DELEGATE_CLI_OFF_HANDLE_CLAUSE,
                        )
                    }
                )
            )
        else:
            adjusted.append(item)
    return tuple(adjusted)
