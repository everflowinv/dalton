"""Thread-handle helpers for server-side tools and ``computer-cli-tokens-off`` wording.

Keeps handle resolution and CLI-off copy overrides in ``src/dalton`` so upstream
files only carry 1–3 line ``DALTON-HOOK(computer-cli-tokens-off)`` calls while
preserving exact upstream wording whenever ``computer_cli_tokens`` is enabled.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import Any
from urllib.parse import quote

from langchain_core.tools import BaseTool
from langgraph.types import Command

#: Web route prefix for a conversation thread; matches ``THREAD_ROUTE_PATH`` in
#: ``integrations/dalton-channel-gateway/src/shared/sandbox-links.ts``.
THREAD_ROUTE_PATH = "/chat/t/"

_DELEGATE_UPSTREAM_HANDLE_CLAUSE = "which target and `la` take"
_DELEGATE_CLI_OFF_HANDLE_CLAUSE = (
    "which target, `agent_output`, and `manage_threads` take"
)


async def authorized_thread_handle(
    user_id: str | None,
    thread_id: str | None,
) -> str | None:
    """Return the current handle of ``thread_id`` when ``user_id`` may read it, else ``None``.

    Single Dalton entry point for authorized handle lookup: delegates to
    ``src.server.services.thread_handles.resolve`` with its default visibility
    rules and returns ``None`` on any failure so callers fall back to UUID.
    """
    uid = str(user_id or "").strip()
    tid = str(thread_id or "").strip()
    if not uid or not tid:
        return None
    try:
        from src.server.services import thread_handles

        found = await thread_handles.resolve(uid, tid)
    except Exception:
        return None
    handle = str(found.handle or "").strip() if found is not None else ""
    return handle or None


async def authorized_thread_handles(
    user_id: str | None,
    thread_ids: Iterable[Any],
) -> dict[str, str]:
    """Resolve current handles for ``thread_ids`` readable by ``user_id``.

    Deduplicates IDs, delegates each lookup to :func:`authorized_thread_handle`,
    and returns only entries with a non-empty handle.
    """
    uid = str(user_id or "").strip()
    if not uid:
        return {}
    handles: dict[str, str] = {}
    seen: set[str] = set()
    for raw in thread_ids:
        tid = str(raw or "").strip()
        if not tid or tid in seen:
            continue
        seen.add(tid)
        handle = await authorized_thread_handle(uid, tid)
        if handle:
            handles[tid] = handle
    return handles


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


async def resolve_thread_ref_with_handle(
    user_id: str,
    thread_id: str,
    tool_call_id: str,
    *,
    not_found_error: str = "thread not found or not owned by user",
) -> tuple[str, str | None] | Command:
    """Resolve a thread UUID or handle via :func:`resolve_thread_ref` and read its authorized handle."""
    resolved_id = await resolve_thread_ref(
        user_id, thread_id, tool_call_id, not_found_error=not_found_error
    )
    if isinstance(resolved_id, Command):
        return resolved_id
    return resolved_id, await authorized_thread_handle(user_id, resolved_id)


def attach_handle(result: dict[str, Any], handle: str | None) -> dict[str, Any]:
    """Attach a non-empty authorized ``handle`` to a tool result dict in place."""
    cleaned = str(handle or "").strip()
    if cleaned:
        result["handle"] = cleaned
    return result


def encode_file_query_param(file_path: str) -> str:
    """Encode a workspace file path for ``?file=`` query parameters."""
    return quote(file_path, safe="-_.~")


def build_thread_url(
    base_url: str | None,
    thread_id: str | None,
    thread_handle: str | None = None,
    *,
    file_path: str | None = None,
) -> str | None:
    """Build ``<base>/chat/t/<handle or thread_id>[?file=...]`` (relative when ``base_url`` is empty).

    Prefers a non-empty authorized ``thread_handle`` and falls back to
    ``thread_id``. Returns ``None`` when neither is provided.
    """
    slug = str(thread_handle or "").strip() or str(thread_id or "").strip()
    if not slug:
        return None
    origin = str(base_url or "").strip().rstrip("/")
    path = f"{THREAD_ROUTE_PATH}{quote(slug, safe='')}"
    url = f"{origin}{path}" if origin else path
    cleaned_file = str(file_path or "").strip()
    if cleaned_file:
        url = f"{url}?file={encode_file_query_param(cleaned_file)}"
    return url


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


def group_chats_access_line(upstream_line: str) -> str:
    """Group-chat access wording without ``la groups`` when la CLI is off."""
    from src.dalton.settings import is_computer_cli_tokens_enabled

    if is_computer_cli_tokens_enabled():
        return upstream_line
    return "You can post in every chat listed."


def should_quote_side_chat_attachment(is_shared_access: bool) -> bool:
    """Return True when side-chat incremental sharing must inline Quote text instead of a CLI Reference."""
    from src.dalton.settings import is_computer_cli_tokens_enabled

    return is_shared_access or not is_computer_cli_tokens_enabled()


async def resolve_transcript_file_namespaces(files: list[Any]) -> list[Any]:
    """Resolve each ``ListedFile.user_id`` from ``thread_transcript_files`` rows.

    Transcripts are written under the workspace owner's blob namespace, whereas
    a colleague's thread in a personal workspace has ``access.owner_id != workspace_owner``.
    Reading the stored namespace from ``thread_transcript_files`` avoids reconstructing
    object keys from the thread owner.
    """
    if not files:
        return files
    from src.server.database import thread_transcripts as transcript_db

    thread_ids = list(dict.fromkeys(f.thread_id for f in files))
    stored_lists = await asyncio.gather(*(transcript_db.own_agent_files(tid) for tid in thread_ids))
    namespaces: dict[tuple[str, str], str] = {
        (row.thread_id, row.path): row.user_id
        for rows in stored_lists
        for row in rows
        if row.user_id
    }
    return [
        replace(f, user_id=ns)
        if (ns := namespaces.get((f.thread_id, f.path))) and ns != f.user_id
        else f
        for f in files
    ]


def message_targets_ref(text: str) -> str:
    """Rewrite ``la message targets`` / ``la message agents`` references and flags when la CLI is off."""
    from src.dalton.settings import is_computer_cli_tokens_enabled

    if is_computer_cli_tokens_enabled():
        return text
    return (
        text.replace("la message targets", "list_message_targets")
        .replace("la message agents", "list_message_agents")
        .replace("--offset", "offset")
        .replace("--workspace", "workspace_id")
    )


def message_targets_tool_copy(tool: BaseTool) -> BaseTool:
    """Rewrite ``la message targets`` / ``la message agents`` in tool copy when la CLI is off."""
    from src.dalton.settings import is_computer_cli_tokens_enabled

    if is_computer_cli_tokens_enabled():
        return tool
    updates: dict[str, Any] = {}
    desc = getattr(tool, "description", None)
    if isinstance(desc, str):
        rewritten = message_targets_ref(desc)
        if rewritten != desc:
            updates["description"] = rewritten
    schema = getattr(tool, "args_schema", None)
    fields = getattr(schema, "model_fields", None) if schema is not None else None
    if fields and any(
        isinstance(f.description, str) and message_targets_ref(f.description) != f.description
        for f in fields.values()
    ):
        import copy

        from pydantic import create_model

        new_fields: dict[str, Any] = {}
        for name, field in fields.items():
            if (
                isinstance(field.description, str)
                and message_targets_ref(field.description) != field.description
            ):
                copied = copy.copy(field)
                copied.description = message_targets_ref(field.description)
                new_fields[name] = (field.annotation, copied)
            else:
                new_fields[name] = (field.annotation, field)
        updates["args_schema"] = create_model(schema.__name__, **new_fields)
    return tool.model_copy(update=updates) if updates else tool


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
