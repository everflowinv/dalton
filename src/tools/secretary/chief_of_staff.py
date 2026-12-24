"""The Chief of Staff's tools: how Home's agent runs the user's workspaces.

# DALTON-HOOK(computer-cli-tokens-off): retain server-side workspace/thread tools.
Each workspace has its own agent, its analyst, and the Chief of Staff in Home
hands work to them rather than doing it in their folders. A hand-off names
its workspace, or in a bot's conversation goes to the one the bot hands work
to: a new one is created first with ``manage_workspaces``, under its own
approval or one the user gave in advance, so the user agrees to the workspace
before any work is handed to it. ``agent_output`` is how it reads a thread, so
``manage_threads`` has no second way to.
"""

import logging
from typing import Annotated, Any  # DALTON-HOOK(cos-bot-create)

from langchain.tools import InjectedState
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from langgraph.types import Command
from pydantic import BaseModel, model_validator

# DALTON-HOOK(computer-cli-tokens-off): pending_read is used by agent_output below.
from harness.agent.limits import pending_read
from harness.agent.middleware.preapproval import preapproved
from src.llms.reasoning import DelegatedEffort
from src.server.contracts.handoff_keys import BOT_HANDS_TO_CONFIG_KEY
from src.tools.agent_messages.target import thread_ref
from src.tools.secretary._commands import (
    HANDOFF_TOOL_NAME,
    InjectedToolCallId,
    error_command,
    success_command,
    verify_thread_owner,
)
# DALTON-HOOK(computer-cli-tokens-off): shared handle resolver for retained server-side thread tools.
from src.dalton.thread_handles import attach_handle, resolve_thread_ref, resolve_thread_ref_with_handle
# DALTON-HOOK(cos-settings-tools): import approval_snapshot for frozen create snapshots
from src.tools.secretary.approvals import approval_snapshot
from src.tools.secretary.dispatch import dispatch
# DALTON-HOOK(computer-cli-tokens-off): retain server-side CoS tools when la CLI is off.
# DALTON-HOOK(cos-settings-tools): wire update action into manage_workspaces.
from src.tools.secretary.tools import (
    _workspaces_delete,
    threads_delete,
    threads_list,
    threads_stop,
    # DALTON-HOOK(workspace-sharing-settings): CoS file access on colleague workspaces
    workspace_file_copy_cos,
    workspace_file_read_cos,
    workspace_file_write_cos,
    workspace_files_list_cos,
    workspaces_archive,
    workspaces_create,
    workspaces_list,
    workspaces_update,
)

logger = logging.getLogger(__name__)


def _timezone(configurable: dict) -> str:
    """The user's zone, which a run's label states its start time in."""
    return configurable.get("timezone") or "UTC"


@tool("manage_workspaces")
async def chief_of_staff_workspaces(
    action: str,
    config: RunnableConfig,
    state: Annotated[dict, InjectedState],
    name: str | None = None,
    description: str | None = None,
    workspace_id: str | None = None,
    # DALTON-HOOK(cos-settings-tools): optional target computer name/id for "create"
    computer: str | None = None,
    # DALTON-HOOK(workspace-sharing-settings): optional path/content for CoS file read/write
    path: str | None = None,
    content: str | None = None,
    dest_path: str | None = None,
    dest_workspace_id: str | None = None,
    # DALTON-HOOK(colleague-access): copy_file docstring below covers strict UTF-8 text files up to 5 MB alongside binary files.
    # DALTON-HOOK(workspace-dedup): override duplicate company workspace check only after explicit user confirmation
    allow_duplicate_company: bool = False,
    # DALTON-HOOK(workspace-dedup): optional coverage unit auto-registration fields for "create"
    coverage_kind: str | None = None,
    ticker: str | None = None,
    display_name: str | None = None,
    skip_coverage_suggestion: bool = False,
    # DALTON-HOOK(workspace-settings-actions): on/off flag for set_auto_ingest / set_team_memory
    enabled: bool | None = None,
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
) -> Command:
    """List the user's and colleagues' shared workspaces, create/update/pin/delete a workspace, or list/read/copy/write files in a workspace.

    For colleague-shared workspaces (separate filesystem): use "list_files"/"read_file" (text only),
    "copy_file" to copy binaries (Excel, PDF, images) into Home or another own workspace before
    sending or linking via folder_path, and "write_file" only when access is "rw".
    Limits: "copy_file" allows Office (.xlsx, .docx, .pptx, .xls, .doc; legacy .ppt is refused —
    ask the owner to save as .pptx), PDF (.pdf), and images (.png, .jpg, .jpeg, .gif, .webp, .bmp,
    .tiff) up to 50 MB, plus strict UTF-8 text (.md, .markdown, .txt, .csv, .tsv, .json, .jsonl,
    .yaml, .yml, .py, .sql, .html, .xml, .log) up to 5 MB; all other types are refused.
    delegate_to_analyst into a colleague-shared workspace needs colleague dispatch enabled and
    current "rw" access; otherwise create the user's own workspace first.

    Args:
        action: "list", "create", "update", "pin", "unpin", "get_settings", "set_auto_ingest", "set_team_memory", "archive", "delete", "list_files", "read_file", "copy_file", or "write_file". "pin"/"unpin" pin one of the user's own workspaces at the top of the list. "get_settings" reads the auto-ingest and team memory switches; "set_auto_ingest"/"set_team_memory" turn one on or off after confirmation. "archive" is only for a stopped Daytona cloud computer (archives the whole computer after web confirmation; if it is running, guide the user to stop and archive it from the web Sandbox Overview panel). "delete" only on explicit user request, after verifying the name and waiting for confirmation.
        name: Workspace name; required for "create", optional for "update" (omit to keep current; "update" needs name or description). Renaming also changes its folder name on its computer; Home cannot be renamed.
        description: Optional description (up to 1,000 chars) for "create"/"update" (omit on "update" to keep current).
        workspace_id: Target workspace ID; required for "update", "pin", "unpin", "set_auto_ingest", "archive", "delete", and file actions (not Home for archive/delete/auto-ingest). Omit or pass "Home" for "get_settings"/"set_team_memory" to target Home.
        computer: Optional target computer for "create": display name from `<activity>` or action "list", full UUID, or unique 8+ char prefix. Omit for the primary computer (or first-time cloud primary setup when supported). Own machines always show a confirmation card.
        path: Relative path inside workspace_id's own folder (e.g. sources/x.md, never prefixed with a workspace folder name); optional prefix for "list_files", required for "read_file", "copy_file", and "write_file".
        content: Full UTF-8 text for "write_file" (requires "rw" access).
        dest_path: Destination path for "copy_file", relative to destination folder (default shared/<filename>).
        dest_workspace_id: Optional destination workspace for "copy_file" (default Home); must be one of the user's own workspaces.
        allow_duplicate_company: For "create": True only after the user confirms past a `company_workspace_exists` refusal (default False).
        coverage_kind: Optional for "create": "company", "sector", or "none" (default). "company"/"sector" also registers and binds a team coverage unit (internal/admin only).
        ticker: Optional stock ticker for "create" with `coverage_kind="company"` (e.g. "NVDA", "0700.HK"; omit for unlisted companies or sectors).
        display_name: Optional coverage-unit display name for "create" (defaults to `name`).
        skip_coverage_suggestion: For "create" retries only: True when the user declined the `coverage_suggestion` coverage unit (default False).
        enabled: Required for "set_auto_ingest" and "set_team_memory": true to enable, false to disable.

    Returns:
        Workspace rows (id/folder/computer/access) for "list"; new id, `folder_path`/`folder_ready` (copy into it only when `folder_ready` is true) and `coverage_unit` for "create"; updated metadata for "update"; file paths/content/size for file actions.
    """
    # DALTON-HOOK(workspace-folder-ready): the create result's folder fields are documented above.
    # DALTON-HOOK(cos-workspace-switches): the summary line, `action` and `workspace_id` above document pin / unpin.
    # DALTON-HOOK(workspace-settings-actions): `action`, `workspace_id`, and `enabled` above document get_settings / set_auto_ingest / set_team_memory.
    # DALTON-HOOK(cos-settings-tools): support manage_workspaces(action="update").
    # DALTON-HOOK(colleague-access): copy_file docstring above covers UTF-8 text files up to 5 MB alongside binary files.
    user_id = config.get("configurable", {}).get("user_id")
    if not user_id:
        return error_command("user_id not found in config", tool_call_id)
    if action == "list":
        return await workspaces_list(user_id, tool_call_id)
    if action == "create":
        return await workspaces_create(
            user_id, name, description, tool_call_id,
            preapproved=preapproved(state, tool_call_id),
            # DALTON-HOOK(cos-settings-tools): pass target computer and frozen confirmation snapshot
            computer=computer,
            snapshot=approval_snapshot(state, tool_call_id),
            # DALTON-HOOK(workspace-dedup): pass explicit duplicate override and coverage registration fields
            allow_duplicate_company=allow_duplicate_company,
            coverage_kind=coverage_kind,
            ticker=ticker,
            display_name=display_name,
            skip_coverage_suggestion=skip_coverage_suggestion,
        )
    # --- DALTON-HOOK(cos-settings-tools): begin ---
    if action == "update":
        return await workspaces_update(
            user_id, workspace_id, name, description, tool_call_id
        )
    # DALTON-HOOK(cos-workspace-switches): pin / unpin through the web's PUT handler
    if action in ("pin", "unpin"):
        from src.dalton.tools.workspace_switch_tools import workspaces_pin

        return await workspaces_pin(
            user_id, workspace_id, action == "pin", tool_call_id
        )
    # DALTON-HOOK(workspace-settings-actions): delegate auto-filing and team memory switches to Dalton
    if action in ("get_settings", "set_auto_ingest", "set_team_memory"):
        from src.dalton.tools.workspace_switch_tools import workspaces_settings

        return await workspaces_settings(user_id, action, workspace_id, enabled, tool_call_id, config=config)
    if action == "archive":
        return await workspaces_archive(
            user_id,
            workspace_id,
            tool_call_id,
            snapshot=approval_snapshot(state, tool_call_id),
        )
    # --- DALTON-HOOK(cos-settings-tools): end ---
    if action == "delete":
        return await _workspaces_delete(user_id, workspace_id, tool_call_id)
    # --- DALTON-HOOK(workspace-sharing-settings): begin ---
    if action == "list_files":
        return await workspace_files_list_cos(
            user_id, workspace_id, path, tool_call_id
        )
    if action == "read_file":
        return await workspace_file_read_cos(
            user_id, workspace_id, path, tool_call_id
        )
    if action == "copy_file":
        return await workspace_file_copy_cos(
            user_id, workspace_id, path, dest_path, tool_call_id,
            dest_workspace_id=dest_workspace_id,
        )
    if action == "write_file":
        return await workspace_file_write_cos(
            user_id, workspace_id, path, content, tool_call_id
        )
    # --- DALTON-HOOK(workspace-sharing-settings): end ---
    # DALTON-HOOK(cos-settings-tools): list update and archive in unknown-action error
    # DALTON-HOOK(cos-workspace-switches): list pin and unpin in unknown-action error
    # DALTON-HOOK(workspace-settings-actions): list get_settings, set_auto_ingest, set_team_memory in unknown-action error
    return error_command(
        f"Unknown action: {action}. Use list, create, update, pin, unpin, get_settings, set_auto_ingest, "
        "set_team_memory, archive, delete, list_files, read_file, copy_file, or write_file.",
        tool_call_id,
    )


class _DelegateInput(BaseModel):
    """The tool's arguments, as its signature names them, read from a saved
    call under the names it was made under too: a call paused on its card
    across a rename is run again with its saved arguments."""

    question: str
    workspace_id: str | None = None
    target: str | None = None
    report_back: bool = True
    model: str | None = None
    effort: DelegatedEffort | None = None
    state: Annotated[dict, InjectedState]
    tool_call_id: Annotated[str, InjectedToolCallId] = ""

    @model_validator(mode="before")
    @classmethod
    def _earlier_names(cls, data: Any) -> Any:
        if not isinstance(data, dict) or "thread_id" not in data:
            return data
        named = dict(data)
        earlier = named.pop("thread_id")
        if named.get("target") is None:
            named["target"] = earlier
        return named


# DALTON-HOOK(computer-cli-tokens-off): the docstring names manage_workspaces, since la is off by default.
@tool(HANDOFF_TOOL_NAME, args_schema=_DelegateInput)
async def delegate_to_analyst(
    question: str,
    config: RunnableConfig,
    state: Annotated[dict, InjectedState],
    workspace_id: str | None = None,
    target: str | None = None,
    report_back: bool = True,
    model: str | None = None,
    effort: DelegatedEffort | None = None,
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
) -> Command:
    """Hand work to a workspace's analyst, who does it there in the background unless the user declines.

    Needs workspace_id or target, except in a bot's conversation that hands
    work to a workspace, where leaving both out hands off there. A workspace
    that does not exist yet is created with manage_workspaces(action="create") first.

    Args:
        question: The task, written for the analyst, who does not see this conversation.
        workspace_id: The workspace whose analyst starts a new thread. Ignored with target. Omit it in a bot's conversation to use the workspace the bot hands work to.
        target: An analyst's conversation to continue, by its handle. A thread id or a link to it also works. While it is mid-turn, the analyst takes the task in before its next step, or as its next turn if that one ends first.
        report_back: Leave True to be told when the analyst finishes, is stopped or fails.
            False only when the user asks for no report, or will follow the work in that
            workspace themselves.
        model: Optional model key to run the analyst on. Pass one only when the user asks
            for a model or a skill's procedure names one; it stays the thread's model for
            later turns. Omitted, the turn runs the thread's own model, or the user's
            default on a new thread. A thread mid-turn takes it only into a turn already
            running that model, and otherwise refuses it until that turn ends.
        effort: Reasoning effort for this and later turns on the analyst's thread.
            Omit to keep the thread's own effort or the user's default. A level the
            model lacks runs at the next one below, and the result says which.
            A thread mid-turn refuses a named effort until that turn ends.

    Returns:
        The analyst's thread and its handle, which target and `la` take; still running. Its report_back field says whether a report-back is coming.
    """
    if not target:
        # A bot's conversation hands to its workspace; dispatch checks it as
        # it checks a named one.
        workspace_id = workspace_id or (config.get("configurable") or {}).get(
            BOT_HANDS_TO_CONFIG_KEY
        )
        if not workspace_id:
            # DALTON-HOOK(computer-cli-tokens-off): direct user-facing error to manage_workspaces when la CLI is off.
            return error_command(
                "No workspace named. Pass workspace_id, or target to continue "
                "a thread. For work no workspace covers, create one with "
                'manage_workspaces(action="create") first, then hand off to it.',
                tool_call_id,
            )
    # Read as message_agent reads its target, so a link to the thread works too.
    thread = (thread_ref(target) or target) if target else None
    # DALTON-HOOK(cos-verbatim-forward): forward state so dispatch attaches latest user verbatim request.
    return await dispatch(
        question, config, workspace_id, thread, report_back, tool_call_id,
        preapproved=preapproved(state, tool_call_id), model=model, effort=effort,
        state=state,
    )


# DALTON-HOOK(computer-cli-tokens-off): retain agent_output and manage_threads alongside delegate_to_analyst.
@tool("agent_output")
async def agent_output(
    thread_id: str,
    config: RunnableConfig,
    turns: int = 1,
    # DALTON-HOOK(share-links): optional slicing params when reading /a/, /s/, /shared/, /m/ share links
    offset_chars: int = 0,
    max_chars: int = 16_000,
    comments_offset_chars: int = 0,
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
) -> Command:
    """Read what a thread's agent wrote, in any of the user's workspaces, while it runs or after. When the user sends a site share link (/a/<code>, /s/<code>, /shared/<code>, /m/<slug>, or /monitors/<slug>), pass it as thread_id to read it.

    Args:
        thread_id: The thread to read, by handle, thread id, or a site share link.
        turns: How many of the most-recent turns to return. Default 1 (only the
            latest turn's output). Pass a larger N for the last N turns, or 0
            for recent history (up to the 50 most recent turns); multiple turns
            are separated by '---'. A turn still streaming returns only that
            live turn.
        offset_chars: For a share link, where the body starts, in characters (default 0). When truncated is true, pass the returned next_offset_chars to read on.
        max_chars: For a share link, maximum body characters to return (default 16000).
        comments_offset_chars: For a share link with comments, where the comments start, in characters (default 0). When comments_truncated is true, pass the returned comments_next_offset_chars to read on.

    Returns:
        The agent's reply text, not its tool calls, each run under a line with its start time, how it ended and whether it was a report-back, and whether the thread is still running. For a share link, returns the share-page view (published file version and comments when allowed, or redacted conversation text with links to its files, /s/<code>?path=…, which this tool also reads).
    """
    configurable = config.get("configurable", {})
    user_id = configurable.get("user_id")
    if not user_id:
        return error_command("user_id not found in config", tool_call_id)

    # DALTON-HOOK(share-links): handle site share links (/a/, /s/, /shared/, /m/, /monitors/) through the single Dalton reader
    from src.dalton.shared_link_reader import try_read_share_link_command
    if (share_cmd := await try_read_share_link_command(thread_id, user_id=user_id, offset_chars=offset_chars, max_chars=max_chars, comments_offset_chars=comments_offset_chars, tool_call_id=tool_call_id)) is not None:
        return share_cmd

    # DALTON-HOOK(short-thread-links): resolve thread handle/UUID and retain authorized handle.
    if isinstance(resolved := await resolve_thread_ref_with_handle(user_id, thread_id, tool_call_id), Command):
        return resolved
    thread_id, resolved_handle = resolved

    if err := await verify_thread_owner(thread_id, user_id, tool_call_id):
        return err

    from src.server.services.thread_output import extract_text_from_thread

    try:
        output = await extract_text_from_thread(
            thread_id, turns, timezone=_timezone(configurable)
        )
    except Exception as e:
        logger.error(f"Failed to extract text from thread {thread_id}: {e}")
        return error_command("failed to retrieve thread output", tool_call_id)

    # Upstream returns a ThreadOutput (None once the thread is deleted mid-read);
    # the tool keeps its dict result: text, status, thread_id, workspace_id.
    if output is None:
        result = {"text": "", "status": "not_found", "thread_id": thread_id, "workspace_id": ""}
    else:
        result = {"thread_id": thread_id, **output._asdict()}
        result["workspace_id"] = result["workspace_id"] or ""
        attach_handle(result, resolved_handle)  # DALTON-HOOK(short-thread-links)

    # A read of a thread mid-run is marked for the loop guard, which cannot
    # tell a poll from the text: a live run's text grows between reads.
    running = result["status"] == "running"
    return success_command(result, tool_call_id, pending_read() if running else None)


@tool("manage_threads")
async def chief_of_staff_threads(
    action: str,
    config: RunnableConfig,
    workspace_id: str | None = None,
    thread_id: str | None = None,
    run_id: str | None = None,
    # DALTON-HOOK(cos-thread-settings): new title for action="rename"
    title: str | None = None,
    # DALTON-HOOK(cos-bot-create): bot creation fields for action="create_bot"
    bot: dict[str, Any] | None = None,
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
    # DALTON-HOOK(cos-thread-settings): this turn's messages, for the user-turn check on writes
    state: Annotated[dict | None, InjectedState] = None,
) -> Command:
    """List the user's threads, stop the turn one is running, rename, pin or archive one, delete one once the user confirms, or create a bot after confirmation.

    Args:
        action: "list", "stop", "rename", "pin", "unpin", "archive", "unarchive",
            "delete", or "create_bot". "stop" ends the turn within a few seconds; the thread and what it
            produced so far stay. "archive" moves the thread out of the thread list and
            ends its scratchpad, wakeups and running commands; "unarchive" brings it back.
            A running thread, this one included, is archived from the web. Rename, pin,
            unpin, archive and unarchive run on a turn the user started, on threads
            the user started.
        workspace_id: For "list", only this workspace's threads; all of them without it. For "create_bot", optional target/default workspace ID.
        thread_id: The thread to act on, by handle or thread id; required for every action except "list" and "create_bot".
        run_id: For "stop", the run_id from the hand-off's delegate_to_analyst result, so
            the stop never ends a turn started there since; omit it to stop whatever the
            thread is running.
        title: For "rename", the new title, up to 255 characters.
        bot: For "create_bot", a dict with optional `preset` (plugin preset id or handle)
            or `name` and `handle`, plus optional `description`, `reach` ("all"/"workspace"),
            `workspace_id`, `reply_style`, and `work_style`; pauses on a confirmation card.
    """
    configurable = config.get("configurable", {})
    user_id = configurable.get("user_id")
    if not user_id:
        return error_command("user_id not found in config", tool_call_id)
    if action == "list":
        return await threads_list(
            user_id, workspace_id, tool_call_id, configurable.get("thread_id")
        )
    # DALTON-HOOK(cos-bot-create): delegate action="create_bot" to Dalton bot_tools
    if action == "create_bot":
        from src.dalton.tools.bot_tools import threads_create_bot
        return await threads_create_bot(user_id, bot, workspace_id, tool_call_id, config=config)
    # DALTON-HOOK(computer-cli-tokens-off): accept thread handles alongside UUIDs in manage_threads.
    if thread_id and isinstance(thread_id := await resolve_thread_ref(user_id, thread_id, tool_call_id), Command):
        return thread_id
    if action == "stop":
        return await threads_stop(
            user_id,
            thread_id,
            configurable.get("thread_id"),
            tool_call_id,
            run_id=run_id,
        )
    if action == "delete":
        return await threads_delete(user_id, thread_id, tool_call_id)
    # DALTON-HOOK(cos-thread-settings): rename / pin / archive through the web's PATCH handler
    from src.dalton.tools.thread_settings import THREAD_UPDATE_ACTIONS, threads_update

    if action == "rename" or action in THREAD_UPDATE_ACTIONS:
        return await threads_update(
            user_id,
            thread_id,
            action,
            title,
            tool_call_id,
            config=config,
            messages=list((state or {}).get("messages") or []),
        )
    # DALTON-HOOK(cos-bot-create): list create_bot in unknown-action error
    return error_command(
        f"Unknown action: {action}. Use list, stop, rename, pin, unpin, archive, "
        "unarchive, delete or create_bot.",
        tool_call_id,
    )


CHIEF_OF_STAFF_TOOLS = [
    chief_of_staff_workspaces,
    delegate_to_analyst,
    agent_output,
    chief_of_staff_threads,
]
