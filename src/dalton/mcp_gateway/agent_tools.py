"""Agent-layer MCP gateway tools (14 tools).

Registers 14 tools on the stateless Dalton ``MCPServer``:
- Workspaces & files: ``list_workspaces``, ``list_workspace_files``, ``read_workspace_file``
- Async tasks: ``submit_research_task``, ``cancel_task``, ``get_task_status``, ``get_task_result``
- Reports & cards: ``list_reports_and_cards``, ``read_report_or_card``
- Personal automations: ``list_automations``, ``run_automation``, ``get_automation_runs``
- Watchlist & portfolio: ``get_watchlist``, ``get_portfolio``

All tools:
- Run through ``guards.run_tool`` (scope, tiered Redis limits, 28s timeout, 24k cap, audit).
- Reuse existing web permission guards (``require_workspace_access``, ``require_thread_access``,
  monitor/shared-document visibility rules, owner-scoped automation/watchlist/portfolio reads).
- Carry ``ToolAnnotations(readOnlyHint=True, destructiveHint=False, ...)`` per lead decision.
- Stay core-universal (zero deployment-proprietary or single-vendor identifiers).
"""

from __future__ import annotations

import asyncio
import json
import logging
import posixpath
import re
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import quote
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import httpx
from fastapi import HTTPException
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from psycopg.rows import dict_row

from harness.core.paths import USER_DATA_DIRS
from src.dalton.access_tiers import get_user_tier, is_internal_tier
from src.dalton.capabilities import CapabilityId, has_capability
from src.dalton.company_identity import reject_company_system_auth
from src.dalton.coverage import service as coverage_service
from src.dalton.database import publications as pub_db
from src.dalton.database import verdicts as verdict_db
from src.dalton.maintenance_gate import enforce_maintenance_admission_for_automation
from src.dalton.mcp_gateway.guards import (
    DEFAULT_SLICE_CHARS,
    McpToolError,
    extract_markdown_toc_and_section,
    hash_text_for_audit,
    refused_dispatch,
    run_tool,
    slice_text,
    task_dispatch_admission,
)
from src.dalton.mcp_gateway.ownership import require_own_thread
from src.dalton.mcp_gateway.server import current_mcp_grant_id, current_mcp_principal
from src.server.utils.pg_sanitize import normalize_uuid
from src.dalton.mcp_gateway.shared import (
    IDEM_TTL_SECONDS as _IDEM_TTL_SECONDS,
    compute_request_key_uuid5 as _shared_compute_request_key_uuid5,
    dispatch_thread_message_asgi as _dispatch_thread_message_asgi,
    get_idem_redis as _get_idem_redis,
    idem_acquire as _shared_idem_acquire,
    idem_complete as _shared_idem_complete,
    idem_release as _idem_release,
    is_valid_uuid as _is_valid_uuid,
    iso_str as _iso,
    public_base_url as _public_base_url,
    dalton_url as _dalton_url,
    resolve_client_prefix as _resolve_client_prefix,
    stamp_origin,
    thread_url as _thread_url,
    to_float as _to_float,
    workspace_url as _workspace_url,
)
from src.dalton.monitors import db as monitor_db
from src.dalton.monitors import service as monitor_service
from src.dalton.monitors import shared_documents
from src.dalton.monitors.permissions import can_view_monitor
from src.dalton.notify.dispatch import build_workspace_file_deep_link
from src.dalton.thread_handles import encode_file_query_param
from src.dalton.sharing import require_thread_access, require_workspace_access
from src.dalton.turn_origin import token_origin_of
from src.server.app.workspace_files import crud as workspace_files_crud
from src.server.contracts.status import drew_nothing, is_live, to_public
from src.server.database import artifacts as artifacts_db
from src.server.database import automation as auto_db
from src.server.database import automation_executions as exec_db
from src.server.database import conversation as conv_db
from src.packs.finance.database import portfolio as portfolio_db
from src.packs.finance.database import watchlist as watchlist_db
from src.server.database import workspace as ws_db
from src.server.database.home_workspace import is_home_id
from src.server.database.pool import get_db_connection
from src.server.database.runs import lifecycle as tl_db
from src.server.database.shared_workspaces import is_holder
from src.server.database.workspace_file_blobs import fetch_blob
from src.server.models.workspace import served_from_mirror
from src.server.services.automation_excerpt import read_run_answer
from src.server.services.automations import lifecycle as automation_lifecycle
from src.server.services.cancel_dispatch import cancel_workflow
from src.server.services.runs.admission import BUSY_STATES
from src.server.services.thread_mutation import ThreadMutationRunner
from src.server.services.thread_output import extract_text_from_thread
from src.server.services.turn_runtime import turn_route
from src.server.services.thread_status import read_thread_runtime_status
from src.server.services.workspace_file_containment import (
    contained_absolute_path,
    contained_sandbox_paths,
)
from src.server.services.workspace_files import (
    owner_work_dir,
    previous_dir_names_of,
    sandbox_if_running,
    to_client_path,
)

logger = logging.getLogger(__name__)

_IDEM_EXEC_TTL_SECONDS: int = _IDEM_TTL_SECONDS * 2
_MCP_TOKEN_ORIGINS: frozenset[str] = frozenset({"oauth", "pat"})
_AUTOMATION_PREVIEW_MAX_CHARS: int = 6_000
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")
_MCP_REQUEST_KEY_NS: UUID = uuid5(NAMESPACE_URL, "dalton:mcp:request_key")
_EXTERNAL_ALLOWED_VISIBILITIES: frozenset[str] = frozenset({"own", "public"})

# Explicit per-tool audit allowlist: sensitive text (prompt, search query, file path,
# section) is never logged in plaintext — only length + SHA-256 summary dicts.
_TOOL_AUDIT_ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "list_workspaces": frozenset({"limit", "offset"}),
    "list_workspace_files": frozenset({"workspace_id", "path_summary"}),
    "read_workspace_file": frozenset(
        {"workspace_id", "path_summary", "offset_chars", "max_chars"}
    ),
    "submit_research_task": frozenset(
        {"workspace_id", "thread_id", "ticker", "has_idempotency_key", "prompt_summary"}
    ),
    "cancel_task": frozenset({"task_id", "run_id"}),
    "get_task_status": frozenset({"task_id", "run_id"}),
    "get_task_result": frozenset({"task_id", "run_id", "offset_chars", "max_chars"}),
    "list_reports_and_cards": frozenset(
        {"kind", "ticker_summary", "query_summary", "limit", "offset"}
    ),
    "read_report_or_card": frozenset(
        {"item_id", "section_summary", "offset_chars", "max_chars"}
    ),
    "list_automations": frozenset({"status", "limit"}),
    "run_automation": frozenset({"automation_id", "has_idempotency_key"}),
    "get_automation_runs": frozenset(
        {"automation_id", "limit", "include_latest_output"}
    ),
    "get_watchlist": frozenset({"watchlist_id"}),
    "get_portfolio": frozenset(),
}

_READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


# ---------------------------------------------------------------------------
# Formatting, URL, Origin & Idempotency Helpers
# ---------------------------------------------------------------------------


def _workspace_file_url(workspace_id: str, path: str) -> str:
    clean_path = str(path or "").strip()
    deep = build_workspace_file_deep_link(
        {"deep_link_path": clean_path},
        public_base=_public_base_url(),
        workspace_id=str(workspace_id),
    )
    if deep:
        return deep
    return _dalton_url(
        f"/chat/{quote(str(workspace_id), safe='')}?file={encode_file_query_param(clean_path)}"
    )


def _automation_url(automation_id: str) -> str:
    return _dalton_url(f"/automations/{quote(str(automation_id), safe='')}")


def _normalize_prompt(prompt: str) -> str:
    return _WHITESPACE_RE.sub(" ", (prompt or "").strip()).lower()


def _short_title_snippet(prompt: str, max_len: int = 80) -> str:
    cleaned = _WHITESPACE_RE.sub(" ", _CONTROL_CHAR_RE.sub(" ", prompt or "")).strip()
    if len(cleaned) <= max_len:
        return cleaned or "研究任务"
    return cleaned[: max_len - 1].rstrip() + "…"


def _audit_args(tool_name: str, fields: dict[str, Any]) -> dict[str, Any]:
    """Filter ``fields`` strictly to the declared audit allowlist for ``tool_name``."""
    allowed = _TOOL_AUDIT_ALLOWED_FIELDS[tool_name]
    return {k: v for k, v in fields.items() if k in allowed}


def _is_agents_system_path(path: str | None) -> bool:
    """Return True when ``path`` targets or resolves inside ``.agents/`` (including virtual files)."""
    if not path:
        return False
    cleaned = str(path).replace("\\", "/").strip()
    if not cleaned:
        return False
    if any(seg.lower() == ".agents" for seg in cleaned.split("/") if seg):
        return True
    normalized = posixpath.normpath(cleaned)
    if any(seg.lower() == ".agents" for seg in normalized.split("/") if seg):
        return True
    stripped = normalized.lstrip("/").lower()
    for vdir in USER_DATA_DIRS:
        vd = vdir.strip("/").lower()
        if stripped == vd or stripped.startswith(vd + "/"):
            return True
    return False


def _compute_request_key(
    *,
    user_id: str,
    tool_name: str,
    idempotency_key: str | None,
    implicit_parts: tuple[str, ...],
    thread_id: str | None = None,
) -> str:
    """Compute a deterministic UUIDv5 key for idempotency and ``ChatRequest.request_key``.

    Explicit ``idempotency_key`` derives a stable UUIDv5 accepted by Postgres
    ``uq_responses_request_key`` (scoped by ``thread_id`` on follow-ups);
    implicit keys omit wall-clock buckets so the 10-minute dedup window starts
    from first acceptance rather than fixed 10-minute clock boundaries.
    """
    return _shared_compute_request_key_uuid5(
        namespace=_MCP_REQUEST_KEY_NS,
        user_id=user_id,
        tool_name=tool_name,
        idempotency_key=idempotency_key,
        implicit_parts=implicit_parts,
        bucket_seconds=None,
        thread_id=thread_id,
    )


async def _idem_acquire(request_key: str) -> tuple[str, dict[str, Any] | None, str | None]:
    return await _shared_idem_acquire(request_key, on_timeout="pending")


async def _idem_complete(
    request_key: str,
    payload: dict[str, Any],
    *,
    ttl_seconds: int = _IDEM_TTL_SECONDS,
) -> None:
    await _shared_idem_complete(
        request_key,
        payload,
        ttl_seconds=ttl_seconds,
    )


async def _resolve_existing_research_receipt(
    existing_run: dict[str, Any],
    *,
    user_id: str,
) -> dict[str, Any]:
    """Build a deduplicated research-task receipt from the existing run's own thread."""
    existing_tid = str(existing_run["conversation_thread_id"])
    existing_rid = (
        str(existing_run["conversation_response_id"])
        if existing_run.get("conversation_response_id") is not None
        else None
    )
    try:
        thread = await conv_db.get_thread_by_id(existing_tid)
    except Exception as exc:
        logger.warning(
            "Failed to load existing thread for deduplicated MCP receipt thread_id=%s: %s",
            existing_tid,
            type(exc).__name__,
        )
        raise McpToolError(
            "service_unavailable",
            "无法读取已有研究任务的线程信息，请稍后使用同一 idempotency_key 重试。",
            retryable=True,
            retry_after_s=5,
        ) from exc

    resolved_ws_id = ""
    thread_meta: dict[str, Any] | None = None
    if isinstance(thread, dict):
        if thread.get("workspace_id"):
            resolved_ws_id = str(thread["workspace_id"]).strip()
        if isinstance(thread.get("metadata"), dict):
            thread_meta = thread["metadata"]

    if not resolved_ws_id:
        raise McpToolError(
            "service_unavailable",
            "无法读取已有研究任务的工作区信息，请稍后使用同一 idempotency_key 重试。",
            retryable=True,
            retry_after_s=5,
        )

    meta_role: Any = None
    if isinstance(thread_meta, dict):
        meta_role = thread_meta.get("role")
        if meta_role not in ("analyst", "chief_of_staff"):
            origin = thread_meta.get("origin")
            if isinstance(origin, dict):
                meta_role = origin.get("role")
    if meta_role in ("analyst", "chief_of_staff"):
        resolved_role: Literal["analyst", "chief_of_staff"] = meta_role
    else:
        resolved_role = (
            "chief_of_staff" if is_home_id(user_id, resolved_ws_id) else "analyst"
        )

    return {
        "task_id": existing_tid,
        "run_id": existing_rid,
        "workspace_id": resolved_ws_id,
        "role": resolved_role,
        "status": "running",
        "deduplicated": True,
        "poll_after_s": 30,
        "dalton_url": _thread_url(existing_tid),
    }


async def _idem_record_execution_id(
    request_key: str,
    execution_id: str,
    *,
    ttl_seconds: int = _IDEM_EXEC_TTL_SECONDS,
) -> None:
    if not execution_id:
        return
    redis_client = _get_idem_redis()
    if redis_client is None:
        return
    try:
        await redis_client.setex(
            f"dalton:mcp:idem_exec:{request_key}",
            max(1, int(ttl_seconds)),
            execution_id,
        )
    except Exception as exc:
        logger.debug(
            "MCP idempotency execution_id Redis write failed for key=%s: %s",
            request_key,
            exc,
        )


async def _idem_get_execution_id(request_key: str) -> str | None:
    redis_client = _get_idem_redis()
    if redis_client is None:
        return None
    try:
        raw = await redis_client.get(f"dalton:mcp:idem_exec:{request_key}")
    except Exception as exc:
        logger.debug(
            "MCP idempotency execution_id Redis read failed for key=%s: %s",
            request_key,
            exc,
        )
        return None
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    cleaned = str(raw).strip()
    return cleaned or None


async def _read_execution_thread_id(execution_id: str, automation_id: str) -> str | None:
    if not execution_id or not _is_valid_uuid(execution_id):
        return None
    exec_row = await exec_db.get_execution_for_settlement(execution_id)
    if (
        isinstance(exec_row, dict)
        and (
            not exec_row.get("automation_id")
            or str(exec_row.get("automation_id")) == automation_id
        )
        and exec_row.get("conversation_thread_id")
    ):
        return str(exec_row["conversation_thread_id"])
    return None


async def _resolve_workspace_real_targets(
    workspace: dict[str, Any] | None,
    caller_user_id: str,
    paths: Sequence[str],
) -> dict[str, str | None] | None:
    """Resolve workspace paths to their canonical targets when a live sandbox is running.

    Returns ``None`` when the workspace is served from backup or has no ready sandbox.
    Otherwise returns ``{raw_path: resolved_target_or_none}`` where ``None`` indicates
    an escaped or unresolvable symlink target.
    """
    if not paths or not isinstance(workspace, dict):
        return None
    ws_id = str(workspace.get("workspace_id") or "").strip()
    if not ws_id or served_from_mirror(workspace.get("status")):
        return None

    ws_owner = str(workspace.get("user_id") or caller_user_id)
    sandbox_owner_id = caller_user_id if is_holder(ws_owner) else ws_owner
    try:
        sandbox = await sandbox_if_running(ws_id, sandbox_owner_id)
    except HTTPException as exc:
        if exc.status_code in (422, 503):
            return None
        raise
    if sandbox is None or not sandbox.is_ready():
        return None

    work_dir = owner_work_dir(workspace)
    previous_dirs = previous_dir_names_of(workspace)

    resolved: dict[str, str | None] = {}
    probe_keys: list[str] = []
    probe_abs: list[str] = []
    for raw_path in paths:
        abs_path = contained_absolute_path(raw_path, work_dir, previous_dirs)
        if abs_path is None:
            resolved[raw_path] = None
            continue
        probe_keys.append(raw_path)
        probe_abs.append(abs_path)

    chunk_size = 100
    for start in range(0, len(probe_abs), chunk_size):
        batch_keys = probe_keys[start : start + chunk_size]
        batch_abs = probe_abs[start : start + chunk_size]
        canonicals = await contained_sandbox_paths(
            sandbox, batch_abs, work_dir=work_dir
        )
        for raw_path, canonical in zip(batch_keys, canonicals, strict=True):
            if canonical is None:
                resolved[raw_path] = None
                continue
            client_path = to_client_path(sandbox, canonical, work_dir)
            if _is_agents_system_path(canonical) or _is_agents_system_path(client_path):
                resolved[raw_path] = (
                    canonical if _is_agents_system_path(canonical) else client_path
                )
            else:
                resolved[raw_path] = client_path
    return resolved


def _map_task_status(
    raw_status: str | None,
) -> Literal["running", "completed", "failed", "stopped", "interrupted"]:
    val = str(raw_status or "").strip().lower()
    if val in ("running", "stopping", "in_progress", "pending", "queued", "streaming"):
        return "running"
    if val in ("failed", "error"):
        return "failed"
    if val == "interrupted":
        return "interrupted"
    if val in ("stopped", "cancelled", "canceled"):
        return "stopped"
    return "completed"


def _compute_elapsed_s(
    run: dict[str, Any] | None, *, mapped_status: str
) -> int | None:
    if not run or not isinstance(run.get("created_at"), datetime):
        return None
    created_at = run["created_at"]
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    end_dt = (
        run.get("completed_at")
        if mapped_status != "running" and isinstance(run.get("completed_at"), datetime)
        else datetime.now(timezone.utc)
    )
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=timezone.utc)
    return max(0, int((end_dt - created_at).total_seconds()))


def _extract_deliverables(run: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    """Read finalized per-turn deliverables from ``metadata.turn_deliverables``.

    Returns ``None`` when ``CHANNEL_GATEWAY`` is disabled (independent core
    installs do not record ``turn_deliverables``), so callers omit the field.
    """
    if not has_capability(CapabilityId.CHANNEL_GATEWAY):
        return None
    meta = (run or {}).get("metadata")
    raw_delivs = meta.get("turn_deliverables") if isinstance(meta, dict) else None
    if not isinstance(raw_delivs, list):
        return []
    deliverables: list[dict[str, Any]] = []
    for d in raw_delivs[:20]:
        if isinstance(d, dict) and d.get("path"):
            deliverables.append(
                {
                    "path": str(d["path"]),
                    "size_bytes": d.get("size"),
                }
            )
    return deliverables


async def _is_thread_busy_for_follow_up(thread_id: str) -> bool:
    """Return True when a thread has an active run, pending confirmation, or mutation."""
    latest = await tl_db.get_latest_attempt(thread_id)
    if latest is not None:
        pub_status = to_public(
            latest.get("status"),
            cancel_requested_at=latest.get("cancel_requested_at"),
        )
        if pub_status in BUSY_STATES or pub_status == "interrupted":
            return True
    return await ThreadMutationRunner.get_instance().is_mutating(thread_id)


async def _resolve_target_run(
    thread_id: str,
    run_id: str | None,
) -> dict[str, Any] | None:
    """Resolve the requested run (verified to belong to ``thread_id``) or the latest attempt."""
    if run_id is not None:
        if not _is_valid_uuid(run_id):
            raise McpToolError("not_found", "任务回合不存在或无权访问。")
        norm_rid = str(UUID(run_id))
        norm_tid = str(UUID(thread_id))
        run = await tl_db.get_run(norm_rid)
        if (
            not isinstance(run, dict)
            or str(run.get("conversation_thread_id") or "").lower() != norm_tid
        ):
            raise McpToolError("not_found", "任务回合不存在或无权访问。")
        return run
    return await tl_db.get_latest_attempt(thread_id)


async def _is_run_superseded_by_retry(thread_id: str, run: dict[str, Any]) -> bool:
    """Return True when a newer run on the same thread shares ``run``'s ``turn_index``."""
    turn_index = run.get("turn_index")
    run_seq = run.get("run_seq")
    norm_tid = normalize_uuid(thread_id)
    if turn_index is None or run_seq is None or norm_tid is None:
        return False
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT 1
                FROM conversation_responses
                WHERE conversation_thread_id = %s
                  AND turn_index = %s
                  AND run_seq > %s
                LIMIT 1
                """,
                (norm_tid, turn_index, run_seq),
            )
            return await cur.fetchone() is not None


async def _read_run_answer_text(thread_id: str, run: dict[str, Any]) -> str:
    if drew_nothing(run):
        return ""
    rid = str(run["conversation_response_id"])
    answer = await read_run_answer(thread_id, rid)
    return answer.text or ""


def _is_mcp_submitted_run(run: dict[str, Any], *, thread_id: str, user_id: str) -> bool:
    if str(run.get("conversation_thread_id") or "").lower() != thread_id.lower():
        return False
    if str(run.get("user_id") or "") != user_id:
        return False
    meta = run.get("metadata")
    if not isinstance(meta, dict):
        return False
    return str(meta.get("turn_sender_token") or "").strip().lower() in _MCP_TOKEN_ORIGINS


def _schedule_desc(automation: dict[str, Any]) -> str:
    trigger = str(automation.get("trigger_type") or "").strip().lower()
    cron = str(automation.get("cron_expression") or "").strip()
    tz = str(automation.get("timezone") or "UTC").strip()
    if cron:
        return f"cron ({cron}, {tz})"
    if trigger == "once":
        next_run = _iso(automation.get("next_run_at"))
        return f"once ({next_run})" if next_run else "once"
    if trigger == "price":
        return "price trigger"
    return trigger or "scheduled"


def _last_run_status(automation: dict[str, Any]) -> str | None:
    last_exec = automation.get("last_execution")
    if isinstance(last_exec, dict):
        st = last_exec.get("status")
        return str(st) if st is not None else None
    st = automation.get("last_run_status")
    return str(st) if st is not None else None


# ---------------------------------------------------------------------------
# Report / Verdict / Monitor Data Helpers
# ---------------------------------------------------------------------------


async def _get_verdict_by_id(verdict_id: str) -> dict[str, Any] | None:
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT verdict_id, user_id, workspace_id, ticker, verdict_at, word,
                       trigger_kind, trigger_ref, progress, next_due, payload,
                       conversation_thread_id, run_id, created_at
                FROM dalton_verdicts
                WHERE verdict_id = %s
                """,
                (verdict_id,),
            )
            row = await cur.fetchone()
    if row is None:
        return None
    return {k: (str(v) if isinstance(v, UUID) else v) for k, v in row.items()}


async def _get_publication_text(publication_id: str) -> str:
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT path, mime, content
                FROM dalton_publication_files
                WHERE publication_id = %s
                ORDER BY path ASC
                """,
                (publication_id,),
            )
            rows = await cur.fetchall()
    if not rows:
        return ""

    def _score(r: dict[str, Any]) -> tuple[int, str]:
        p = str(r.get("path") or "").lower()
        m = str(r.get("mime") or "").lower()
        if p.endswith(".md") or "markdown" in m:
            return (0, p)
        if p.endswith(".txt") or m.startswith("text/"):
            return (1, p)
        return (2, p)

    ordered = sorted((dict(r) for r in rows), key=_score)
    for row in ordered:
        raw = row.get("content")
        if raw is None:
            continue
        if isinstance(raw, memoryview):
            raw = raw.tobytes()
        if isinstance(raw, (bytes, bytearray)):
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
        if isinstance(raw, str):
            return raw
    return ""


async def _read_artifact_entry_text(
    *,
    artifact_id: str,
    published_seq: int,
    entry_path: str,
) -> str:
    if not artifact_id or published_seq <= 0 or not entry_path:
        return ""
    stored = await artifacts_db.get_version_file(artifact_id, published_seq, entry_path)
    if stored is None:
        return ""
    raw = stored.content
    if raw is None:
        try:
            raw = await fetch_blob(stored.user_id, stored.sha256)
        except Exception as exc:
            logger.debug(
                "Failed to fetch artifact blob artifact_id=%s seq=%d: %s",
                artifact_id,
                published_seq,
                exc,
            )
            return ""
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _format_verdict_markdown(row: dict[str, Any]) -> tuple[str, str]:
    word = str(row.get("word") or "").strip()
    ticker = str(row.get("ticker") or "").strip()
    trigger_kind = str(row.get("trigger_kind") or "").strip()
    verdict_at = _iso(row.get("verdict_at")) or ""
    progress = str(row.get("progress") or "").strip()
    next_due = str(row.get("next_due") or "").strip()
    payload = row.get("payload")

    parts = [f"## 结论摘要\n\n- 标的：{ticker or '—'}\n- 结论：{word or '—'}\n- 触发类型：{trigger_kind or '—'}\n- 时间：{verdict_at or '—'}"]
    if progress:
        parts.append(f"## 进展\n\n{progress}")
    if next_due:
        parts.append(f"## 后续跟踪\n\n{next_due}")
    if isinstance(payload, dict) and payload:
        summary_text = str(
            payload.get("summary")
            or payload.get("thesis_summary")
            or payload.get("reason")
            or ""
        ).strip()
        if summary_text:
            parts.append(f"## 详细说明\n\n{summary_text}")
        parts.append(
            "## 结构化详情\n\n```json\n"
            + json.dumps(payload, ensure_ascii=False, indent=2, default=str)
            + "\n```"
        )
    elif payload:
        parts.append(f"## 详细说明\n\n{payload}")

    summary = word or progress or (
        str(payload.get("summary") or "") if isinstance(payload, dict) else ""
    )
    return summary[:300], "\n\n".join(parts)


async def read_visible_workspace_file(
    *,
    user_id: str,
    workspace_id: str,
    path: str,
    offset_chars: int = 0,
    max_chars: int = DEFAULT_SLICE_CHARS,
) -> dict[str, Any]:
    """Read a workspace text file after enforcing ``require_workspace_access(need='read')``."""
    ws_id = str(workspace_id or "").strip()
    file_path = str(path or "").strip()
    if not ws_id or not file_path:
        raise McpToolError("invalid_argument", "workspace_id 与 path 均不能为空。")
    ws = await require_workspace_access(ws_id, user_id)
    if _is_agents_system_path(file_path):
        raise McpToolError("not_found", "文件不存在或无权访问。")
    file_targets = await _resolve_workspace_real_targets(ws, user_id, [file_path])
    if file_targets is not None:
        resolved_target = file_targets.get(file_path)
        if resolved_target is None or _is_agents_system_path(resolved_target):
            raise McpToolError("not_found", "文件不存在或无权访问。")
    try:
        res = await workspace_files_crud.read_workspace_file(
            workspace_id=ws_id,
            x_user_id=user_id,
            path=file_path,
            offset=0,
            limit=workspace_files_crud.DEFAULT_READ_LIMIT_LINES,
            unlimited=True,
            backup_ok=True,
        )
    except HTTPException as exc:
        if exc.status_code == 415:
            raise McpToolError(
                "binary_file",
                f"该文件为二进制格式，无法直接按文本读取，请在网页端查看或下载：{_workspace_file_url(ws_id, file_path)}",
                retryable=False,
            ) from exc
        if exc.status_code == 413:
            raise McpToolError(
                "file_too_large",
                f"该文件过大，无法直接按文本读取，请在网页端查看或下载：{_workspace_file_url(ws_id, file_path)}",
                retryable=False,
            ) from exc
        raise

    resolved_path = str(res.get("path") or file_path)
    if _is_agents_system_path(resolved_path):
        raise McpToolError("not_found", "文件不存在或无权访问。")
    raw_content = str(res.get("content") or "")
    sliced = slice_text(raw_content, offset_chars=offset_chars, max_chars=max_chars)
    return {
        "workspace_id": ws_id,
        "path": resolved_path,
        "content": sliced["slice"],
        "offset_chars": sliced["offset_chars"],
        "next_offset_chars": sliced["next_offset_chars"],
        "truncated": sliced["truncated"],
        "total_chars": sliced["total_chars"],
        "dalton_url": _workspace_file_url(ws_id, resolved_path),
    }


async def list_visible_reports_and_cards(
    *,
    user_id: str,
    kind: Literal["all", "publication", "verdict", "monitor"] = "all",
    ticker: str | None = None,
    query: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """Aggregate publications, verdicts, monitors, and shared docs visible to ``user_id``."""
    safe_limit = max(1, min(int(limit), 50))
    safe_offset = max(0, int(offset))
    ticker_filter = str(ticker).strip().upper() if ticker else None
    query_filter = str(query).strip().lower() if query else None

    tier = await get_user_tier(user_id)
    is_elevated = is_internal_tier(tier)

    collected: list[dict[str, Any]] = []

    if kind in ("all", "publication"):
        own_ws, _ = await ws_db.get_workspaces_for_user(
            user_id, limit=100, offset=0, include_deleted=False, include_home=False
        )
        for ws in own_ws:
            ws_id = str(ws["workspace_id"])
            pubs = await pub_db.list_publications(ws_id, limit=50)
            for pub in pubs:
                pub_id = str(pub["publication_id"])
                audit_sum = pub.get("audit_summary")
                summary_str = ""
                if isinstance(audit_sum, dict):
                    summary_str = str(audit_sum.get("summary") or "")
                collected.append(
                    {
                        "item_id": f"pub:{pub_id}",
                        "kind": "publication",
                        "title": str(pub.get("title") or ""),
                        "ticker": str(pub.get("ticker") or "") or None,
                        "summary": summary_str[:240],
                        "updated_at": _iso(
                            pub.get("created_at") or pub.get("published_date")
                        )
                        or "",
                        "dalton_url": _dalton_url(
                            f"/chat?workspace={quote(ws_id, safe='')}&publication={quote(pub_id, safe='')}"
                        ),
                    }
                )

    if kind in ("all", "verdict"):
        verdicts = await verdict_db.list_user_verdicts(user_id, limit=100)
        for v in verdicts:
            vid = str(v["verdict_id"])
            v_ws = str(v.get("workspace_id") or "")
            v_ticker = str(v.get("ticker") or "") or None
            v_word = str(v.get("word") or "")
            v_progress = str(v.get("progress") or "")
            collected.append(
                {
                    "item_id": f"verdict:{vid}",
                    "kind": "verdict",
                    "title": f"{v_ticker or ''} {v_word}".strip() or vid,
                    "ticker": v_ticker,
                    "summary": (v_progress or v_word)[:240],
                    "updated_at": _iso(v.get("verdict_at") or v.get("created_at"))
                    or "",
                    "dalton_url": _dalton_url(
                        f"/chat?workspace={quote(v_ws, safe='')}&verdict={quote(vid, safe='')}"
                    )
                    if v_ws
                    else _dalton_url("/chat"),
                }
            )

    if kind in ("all", "monitor"):
        monitors = await monitor_service.list_monitors_for_user(user_id)
        for m in monitors:
            vis = str(m.get("visibility") or "").strip().lower()
            if not is_elevated and vis not in _EXTERNAL_ALLOWED_VISIBILITIES:
                continue
            mid = str(m.get("monitor_id") or m.get("slug") or "")
            slug = str(m.get("slug") or "")
            collected.append(
                {
                    "item_id": f"mon:{mid}",
                    "kind": "monitor",
                    "title": str(m.get("title") or slug or mid),
                    "ticker": None,
                    "summary": str(m.get("description") or "")[:240],
                    "updated_at": _iso(m.get("updated_at") or m.get("created_at"))
                    or "",
                    "dalton_url": _dalton_url(f"/m/{quote(slug, safe='')}")
                    if slug
                    else _dalton_url("/chat"),
                }
            )

        docs = await shared_documents.list_shared_documents_for_user(user_id)
        for d in docs:
            vis = str(d.get("visibility") or "").strip().lower()
            if not is_elevated and vis not in _EXTERNAL_ALLOWED_VISIBILITIES:
                continue
            art_id = str(d.get("artifact_id") or "").strip()
            if not art_id:
                continue
            art_code = str(d.get("artifact_code") or "")
            collected.append(
                {
                    "item_id": f"doc:{art_id}",
                    "kind": "monitor",
                    "title": str(d.get("title") or d.get("file_name") or art_id),
                    "ticker": None,
                    "summary": str(d.get("entry_path") or "")[:240],
                    "updated_at": _iso(d.get("updated_at") or d.get("created_at"))
                    or "",
                    "dalton_url": _dalton_url(f"/a/{quote(art_code, safe='')}")
                    if art_code
                    else _dalton_url("/chat"),
                }
            )

    if ticker_filter:
        collected = [
            it
            for it in collected
            if ticker_filter in str(it.get("ticker") or "").upper()
            or ticker_filter in str(it.get("title") or "").upper()
        ]
    if query_filter:
        collected = [
            it
            for it in collected
            if query_filter in str(it.get("title") or "").lower()
            or query_filter in str(it.get("summary") or "").lower()
            or query_filter in str(it.get("ticker") or "").lower()
        ]

    collected.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
    page = collected[safe_offset : safe_offset + safe_limit]
    return {
        "items": page,
        "has_more": safe_offset + len(page) < len(collected),
    }


async def read_visible_report_or_card(
    *,
    user_id: str,
    item_id: str,
    section: str | None = None,
    offset_chars: int = 0,
    max_chars: int = DEFAULT_SLICE_CHARS,
) -> dict[str, Any]:
    """Read a publication, verdict, monitor, or shared doc visible to ``user_id``."""
    raw_item_id = str(item_id or "").strip()
    if ":" not in raw_item_id:
        raise McpToolError(
            "invalid_argument",
            "item_id 格式无效，应以 pub:、verdict:、mon: 或 doc: 开头。",
        )
    prefix, target_id = raw_item_id.split(":", 1)
    prefix = prefix.strip().lower()
    target_id = target_id.strip()
    if not target_id:
        raise McpToolError("invalid_argument", "item_id 缺少有效标识。")

    title = ""
    ticker_val: str | None = None
    summary = ""
    full_text = ""
    url = _dalton_url("/chat")

    if prefix == "pub":
        pub = await pub_db.get_publication(target_id)
        if pub is None:
            raise McpToolError("not_found", "报告不存在或无权访问。")
        if pub.get("workspace_id"):
            await require_workspace_access(
                str(pub["workspace_id"]), user_id
            )
        elif str(pub.get("user_id") or "") != user_id:
            raise McpToolError("not_found", "报告不存在或无权访问。")

        title = str(pub.get("title") or "")
        ticker_val = str(pub.get("ticker") or "") or None
        audit_sum = pub.get("audit_summary")
        if isinstance(audit_sum, dict):
            summary = str(audit_sum.get("summary") or "")[:300]
        full_text = await _get_publication_text(target_id)
        ws_id = str(pub.get("workspace_id") or "")
        url = (
            _dalton_url(
                f"/chat?workspace={quote(ws_id, safe='')}&publication={quote(target_id, safe='')}"
            )
            if ws_id
            else _dalton_url("/chat")
        )

    elif prefix == "verdict":
        row = await _get_verdict_by_id(target_id)
        if row is None:
            raise McpToolError("not_found", "结论卡不存在或无权访问。")
        if row.get("workspace_id"):
            await require_workspace_access(
                str(row["workspace_id"]), user_id
            )
        elif str(row.get("user_id") or "") != user_id:
            raise McpToolError("not_found", "结论卡不存在或无权访问。")

        ticker_val = str(row.get("ticker") or "") or None
        title = f"{ticker_val or ''} {row.get('word') or ''}".strip() or target_id
        summary, full_text = _format_verdict_markdown(row)
        ws_id = str(row.get("workspace_id") or "")
        url = (
            _dalton_url(
                f"/chat?workspace={quote(ws_id, safe='')}&verdict={quote(target_id, safe='')}"
            )
            if ws_id
            else _dalton_url("/chat")
        )

    elif prefix in ("mon", "doc"):
        tier = await get_user_tier(user_id)
        is_elevated = is_internal_tier(tier)
        monitor = None
        doc = None
        if prefix == "mon":
            monitor = await monitor_db.get_monitor_by_id(target_id)
            if monitor is None:
                monitor = await monitor_db.get_monitor_by_slug(target_id)
            if (
                monitor is not None
                and await shared_documents.get_shared_document_by_artifact_id(
                    monitor.artifact_id
                )
                is not None
            ):
                # Regular-share HTML takes precedence over its deactivated monitor row.
                target_id = monitor.artifact_id
                monitor = None
        if monitor is not None:
            vis = str(getattr(monitor, "visibility", "") or "").strip().lower()
            if not is_elevated and vis not in _EXTERNAL_ALLOWED_VISIBILITIES:
                raise McpToolError("not_found", "监控面板不存在或无权访问。")
            if not await can_view_monitor(monitor, user_id):
                raise McpToolError("not_found", "监控面板不存在或无权访问。")
            title = str(monitor.title or monitor.slug)
            summary = str(monitor.entry_path or monitor.category or "")[:300]
            full_text = await _read_artifact_entry_text(
                artifact_id=monitor.artifact_id,
                published_seq=monitor.effective_seq,
                entry_path=monitor.entry_path or "",
            )
            url = _dalton_url(f"/m/{quote(monitor.slug, safe='')}")
        else:
            try:
                doc = await shared_documents.get_shared_document_by_artifact(
                    target_id, viewer_id=user_id
                )
            except HTTPException as exc:
                if exc.status_code in (403, 404):
                    raise McpToolError("not_found", "文档不存在或无权访问。") from exc
                raise
            if doc is None:
                raise McpToolError("not_found", "文档不存在或无权访问。")
            vis = str(doc.get("visibility") or "").strip().lower()
            if not is_elevated and vis not in _EXTERNAL_ALLOWED_VISIBILITIES:
                raise McpToolError("not_found", "文档不存在或无权访问。")
            art_id = str(doc.get("artifact_id") or target_id)
            entry_path = str(doc.get("entry_path") or "")
            published_seq = int(doc.get("published_seq") or 0)
            art_code = str(doc.get("artifact_code") or "")
            title = str(doc.get("title") or entry_path or target_id)
            url = (
                _dalton_url(f"/a/{quote(art_code, safe='')}")
                if art_code
                else _dalton_url("/chat")
            )
            from src.dalton.shared_comments import db as comments_db
            from src.dalton.shared_link_reader import (
                ShareLinkReadError,
                read_commentable_document_comments_text,
                read_entry_content_text,
            )

            entry_path = await comments_db.get_published_entry_path(
                art_id, published_seq, fallback=entry_path
            )
            summary = entry_path[:300]
            try:
                full_text, _file_kind = await read_entry_content_text(
                    artifact_id=art_id,
                    version_seq=published_seq,
                    entry_path=entry_path,
                    share_url=url,
                )
            except ShareLinkReadError as exc:
                raise McpToolError("not_found", exc.message) from exc
            can_comment, comments_text = await read_commentable_document_comments_text(
                art_id, identities=[user_id]
            )
            if can_comment and comments_text:
                full_text = f"{full_text}\n\n---\n\n评论：\n{comments_text}"
    else:
        raise McpToolError(
            "invalid_argument",
            "item_id 前缀不受支持，请使用 pub:、verdict:、mon: 或 doc:。",
        )

    section_arg = str(section).strip() if section else None
    toc, selected_text = extract_markdown_toc_and_section(full_text, section_arg)
    if section_arg and not selected_text:
        section_preview = _short_title_snippet(section_arg, max_len=80)
        raise McpToolError(
            "not_found",
            f"未找到指定章节「{section_preview}」，请参考目录 toc 或留空 section 按 offset_chars 阅读。",
        )
    sliced = slice_text(selected_text, offset_chars=offset_chars, max_chars=max_chars)
    return {
        "item_id": raw_item_id,
        "title": title,
        "ticker": ticker_val,
        "summary": summary,
        "toc": toc if offset_chars == 0 else [],
        "content_slice": sliced["slice"],
        "offset_chars": sliced["offset_chars"],
        "next_offset_chars": sliced["next_offset_chars"],
        "truncated": sliced["truncated"],
        "total_chars": sliced["total_chars"],
        "dalton_url": url,
    }


# ---------------------------------------------------------------------------
# Tool Registration (14 tools)
# ---------------------------------------------------------------------------


def register_agent_tools(server: MCPServer) -> None:
    """Register the 13 Step-2 agent-layer tools on ``server``."""

    # 1. list_workspaces
    @server.tool(
        name="list_workspaces",
        description="列出当前用户有权限访问的工作区列表（分页返回名称、状态、更新时间与网页链接）。",
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def list_workspaces(limit: int = 20, offset: int = 0) -> dict[str, Any]:
        safe_limit = max(1, min(int(limit), 50))
        safe_offset = max(0, int(offset))

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            rows, total = await ws_db.get_workspaces_for_user(
                principal.user_id,
                limit=safe_limit,
                offset=safe_offset,
                include_deleted=False,
                include_home=False,
            )
            items = [
                {
                    "workspace_id": str(w["workspace_id"]),
                    "name": str(w.get("name") or ""),
                    "status": str(w.get("status") or ""),
                    "updated_at": _iso(w.get("updated_at") or w.get("last_activity_at")),
                    "dalton_url": _workspace_url(str(w["workspace_id"])),
                }
                for w in rows
            ]
            return {
                "items": items,
                "total": int(total),
                "has_more": safe_offset + len(items) < int(total),
            }

        return await run_tool(
            "list_workspaces",
            scope="agent:read",
            kind="read",
            args_summary=_audit_args(
                "list_workspaces", {"limit": safe_limit, "offset": safe_offset}
            ),
            fn=_impl,
        )

    # 2. list_workspace_files
    @server.tool(
        name="list_workspace_files",
        description="列出指定工作区内的文件与目录清单（校验工作区读权限，支持子路径过滤）。",
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def list_workspace_files(
        workspace_id: str,
        path: str = "",
        include_system: bool = False,
    ) -> dict[str, Any]:
        ws_id = str(workspace_id or "").strip()
        rel_path = str(path or "").strip()
        _ = include_system  # MCP file tools never expose system directories (.agents/).

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            if not ws_id:
                raise McpToolError("invalid_argument", "workspace_id 不能为空。")
            ws = await require_workspace_access(
                ws_id, principal.user_id
            )
            if _is_agents_system_path(rel_path):
                raise McpToolError("not_found", "路径不存在或无权访问。")
            if rel_path and rel_path not in (".", "./", "/"):
                dir_targets = await _resolve_workspace_real_targets(
                    ws, principal.user_id, [rel_path]
                )
                if dir_targets is not None:
                    resolved_dir = dir_targets.get(rel_path)
                    if resolved_dir is None or _is_agents_system_path(resolved_dir):
                        raise McpToolError("not_found", "路径不存在或无权访问。")
            listing = await workspace_files_crud.list_workspace_files(
                workspace_id=ws_id,
                x_user_id=principal.user_id,
                path=rel_path or ".",
                include_system=False,
                pattern="**/*",
                wait_for_sandbox=False,
                auto_start=False,
                backup_ok=True,
            )
            if _is_agents_system_path(str(listing.get("path") or "")):
                raise McpToolError("not_found", "路径不存在或无权访问。")
            raw_files = listing.get("files") or []
            candidates: list[dict[str, Any]] = []
            for item in raw_files:
                if isinstance(item, dict):
                    entry_path = str(item.get("path") or item.get("name") or "")
                    declared_target = str(
                        item.get("resolved_path")
                        or item.get("real_path")
                        or item.get("target")
                        or ""
                    )
                    if _is_agents_system_path(entry_path) or _is_agents_system_path(
                        declared_target
                    ):
                        continue
                    candidates.append(
                        {
                            "path": entry_path,
                            "type": str(
                                item.get("type")
                                or ("dir" if item.get("is_dir") else "file")
                            ),
                            "size_bytes": item.get("size_bytes")
                            if item.get("size_bytes") is not None
                            else item.get("size"),
                            "updated_at": _iso(
                                item.get("updated_at") or item.get("mtime")
                            ),
                        }
                    )
                else:
                    entry_path = str(item)
                    if _is_agents_system_path(entry_path):
                        continue
                    candidates.append(
                        {
                            "path": entry_path,
                            "type": "file",
                            "size_bytes": None,
                            "updated_at": None,
                        }
                    )
            if candidates and listing.get("source") != "database":
                entry_targets = await _resolve_workspace_real_targets(
                    ws, principal.user_id, [c["path"] for c in candidates]
                )
                if entry_targets is not None:
                    entries = [
                        c
                        for c in candidates
                        if (target := entry_targets.get(c["path"])) is not None
                        and not _is_agents_system_path(target)
                    ]
                else:
                    entries = candidates
            else:
                entries = candidates
            return {
                "workspace_id": ws_id,
                "path": rel_path or ".",
                "entries": entries,
            }

        return await run_tool(
            "list_workspace_files",
            scope="agent:read",
            kind="read",
            args_summary=_audit_args(
                "list_workspace_files",
                {
                    "workspace_id": ws_id,
                    "path_summary": hash_text_for_audit(rel_path) if rel_path else None,
                },
            ),
            fn=_impl,
        )

    # 3. read_workspace_file
    @server.tool(
        name="read_workspace_file",
        description="读取工作区内的文本文件内容，超长文件支持通过 offset_chars 与 max_chars 分段续读。",
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def read_workspace_file(
        workspace_id: str,
        path: str,
        offset_chars: int = 0,
        max_chars: int = DEFAULT_SLICE_CHARS,
    ) -> dict[str, Any]:
        ws_id = str(workspace_id or "").strip()
        file_path = str(path or "").strip()

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            return await read_visible_workspace_file(
                user_id=principal.user_id,
                workspace_id=ws_id,
                path=file_path,
                offset_chars=offset_chars,
                max_chars=max_chars,
            )

        return await run_tool(
            "read_workspace_file",
            scope="agent:read",
            kind="read",
            args_summary=_audit_args(
                "read_workspace_file",
                {
                    "workspace_id": ws_id,
                    "path_summary": hash_text_for_audit(file_path),
                    "offset_chars": offset_chars,
                    "max_chars": max_chars,
                },
            ),
            fn=_impl,
        )

    # 4. submit_research_task
    @server.tool(
        name="submit_research_task",
        description=(
            "异步提交研究分析任务并立即返回 task_id 与 run_id（后台耗时 2–20 分钟）。"
            "不传 thread_id 时新建对话（不传 workspace_id 交给本人 Home，传入时交给对应工作区分析师）；"
            "传入本人已有对话的 thread_id 可在该对话继续追问，对话正在进行中时会返回 busy，请稍后重试。"
            "重试请传同一 idempotency_key 防止重复执行，提交后请勿在同轮循环轮询状态。"
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def submit_research_task(
        prompt: str,
        workspace_id: str | None = None,
        ticker: str | None = None,
        idempotency_key: str | None = None,
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        cleaned_prompt = str(prompt or "").strip()
        ws_arg = str(workspace_id).strip() if workspace_id else None
        ticker_arg = str(ticker).strip().upper() if ticker else None
        idem_arg = str(idempotency_key).strip() if idempotency_key else None
        tid_arg = str(thread_id).strip() if thread_id else None

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            if not cleaned_prompt:
                raise McpToolError("invalid_argument", "prompt 不能为空。")

            is_follow_up = bool(tid_arg)
            target_tid: str | None = None
            if is_follow_up:
                assert tid_arg is not None
                thread_meta = await require_own_thread(principal, tid_arg)
                target_tid = str(UUID(tid_arg))
                thread_ws_id = str(thread_meta.get("workspace_id") or "").strip()
                if ws_arg:
                    norm_ws_arg = (
                        str(UUID(ws_arg)) if _is_valid_uuid(ws_arg) else ws_arg.lower()
                    )
                    norm_thread_ws = (
                        str(UUID(thread_ws_id))
                        if _is_valid_uuid(thread_ws_id)
                        else thread_ws_id.lower()
                    )
                    if norm_ws_arg != norm_thread_ws:
                        raise McpToolError(
                            "invalid_argument",
                            "传入的 workspace_id 与目标对话所在工作区不一致。",
                        )
                target_ws_id = thread_ws_id
                role: Literal["analyst", "chief_of_staff"] = (
                    "chief_of_staff"
                    if is_home_id(principal.user_id, target_ws_id)
                    else "analyst"
                )
            elif ws_arg:
                ws = await require_workspace_access(
                    ws_arg, principal.user_id
                )
                route = turn_route(principal.user_id, ws)
                target_ws_id = route.workspace_id
                role = route.role
            else:
                home_ws = await ws_db.get_or_create_home_workspace(principal.user_id)
                target_ws_id = str(home_ws["workspace_id"])
                role = turn_route(principal.user_id, None).role

            implicit_parts = (
                (
                    target_ws_id,
                    target_tid or "",
                    ticker_arg or "",
                    _normalize_prompt(cleaned_prompt),
                )
                if is_follow_up
                else (
                    target_ws_id,
                    ticker_arg or "",
                    _normalize_prompt(cleaned_prompt),
                )
            )
            idem_key = _compute_request_key(
                user_id=principal.user_id,
                tool_name="submit_research_task",
                idempotency_key=idem_arg,
                implicit_parts=implicit_parts,
                thread_id=target_tid if is_follow_up else None,
            )
            accepted_mono = time.monotonic()

            def _remaining_ttl() -> int:
                return max(1, int(_IDEM_TTL_SECONDS - (time.monotonic() - accepted_mono)))

            # Layer 1: Redis 10-minute idempotency window (from first acceptance) + in-flight lock.
            idem_state, cached, lock_token = await _idem_acquire(idem_key)
            if idem_state == "hit" and cached is not None:
                return {**cached, "deduplicated": True}
            if idem_state == "pending":
                raise McpToolError(
                    "conflict",
                    "相同研究任务正在处理中，请稍后使用同一 idempotency_key 重试。",
                    retryable=True,
                    retry_after_s=5,
                )

            if idem_arg:
                dispatch_request_key = idem_key
            else:
                run_nonce = lock_token or uuid4().hex
                dispatch_request_key = str(
                    uuid5(
                        _MCP_REQUEST_KEY_NS,
                        f"{principal.user_id}:submit_research_task:implicit_run:{idem_key}:{run_nonce}",
                    )
                )

            dispatch_state: Literal["before", "in_flight", "sent"] = "before"
            try:
                # Layer 2: Database-level dedup via conversation_responses.request_key
                # BEFORE checking busy state, consuming daily quota, or entering concurrency lock.
                if idem_arg:
                    existing_run = await tl_db.find_run_by_request_key(
                        dispatch_request_key
                    )
                    if (
                        existing_run is not None
                        and str(existing_run.get("user_id") or "") == principal.user_id
                    ):
                        payload = await _resolve_existing_research_receipt(
                            existing_run,
                            user_id=principal.user_id,
                        )
                        await _idem_complete(
                            idem_key,
                            payload,
                            ttl_seconds=_remaining_ttl(),
                        )
                        return payload

                try:
                    user_tier = await get_user_tier(principal.user_id)
                except Exception:
                    user_tier = "external"

                grant_id = current_mcp_grant_id()
                client_prefix = await _resolve_client_prefix(grant_id)
                title = f"[{client_prefix}] {_short_title_snippet(cleaned_prompt)}"
                origin_meta = stamp_origin(
                    principal, grant_id=grant_id, client_name=client_prefix
                )
                origin_meta["role"] = role

                dispatch_thread_id = target_tid if is_follow_up and target_tid else str(uuid4())
                dispatch_prompt = (
                    f"[{ticker_arg}] {cleaned_prompt}"
                    if ticker_arg and ticker_arg not in cleaned_prompt.upper()
                    else cleaned_prompt
                )

                async def _follow_up_precheck() -> None:
                    assert target_tid is not None
                    if await _is_thread_busy_for_follow_up(target_tid):
                        raise McpToolError(
                            "busy",
                            "这个对话正在进行中或等待网页确认，请稍后再追问。",
                            retryable=True,
                            retry_after_s=10,
                        )

                # Serialize per-account lock -> follow-up busy precheck -> concurrency check -> daily quota -> dispatch.
                async with task_dispatch_admission(
                    user_id=principal.user_id,
                    user_tier=user_tier,
                    precheck=_follow_up_precheck if is_follow_up else None,
                ):
                    if not is_follow_up:
                        await conv_db.create_thread(
                            conversation_thread_id=dispatch_thread_id,
                            workspace_id=target_ws_id,
                            current_status="completed",
                            title=title,
                            platform="mcp",
                            metadata=origin_meta,
                            user_id=principal.user_id,
                            created_by=principal.user_id,
                        )
                    dispatch_state = "in_flight"
                    status_code, resp_data = await _dispatch_thread_message_asgi(
                        thread_id=dispatch_thread_id,
                        workspace_id=target_ws_id,
                        user_id=principal.user_id,
                        prompt=dispatch_prompt,
                        request_key=dispatch_request_key,
                        turn_sender_token=token_origin_of(principal),
                    )
                    if status_code < 400:
                        dispatch_state = "sent"

                if status_code == 409:
                    dup_run = await tl_db.find_run_by_request_key(dispatch_request_key)
                    if (
                        dup_run is not None
                        and str(dup_run.get("user_id") or "") == principal.user_id
                    ):
                        dispatch_state = "before"
                        payload = await _resolve_existing_research_receipt(
                            dup_run,
                            user_id=principal.user_id,
                        )
                        await _idem_complete(
                            idem_key,
                            payload,
                            ttl_seconds=_remaining_ttl(),
                        )
                        return payload
                    dispatch_state = "before"
                    detail = (
                        resp_data.get("detail")
                        if isinstance(resp_data.get("detail"), dict)
                        else {}
                    )
                    conflict_code = str(detail.get("code") or "").strip().lower()
                    if conflict_code in BUSY_STATES:
                        raise McpToolError(
                            "busy",
                            "这个对话正在进行中，请等当前任务完成后再追问。",
                            retryable=True,
                            retry_after_s=10,
                        )
                    raise McpToolError(
                        "conflict",
                        "目标工作区或线程当前繁忙，请稍后重试。",
                        retryable=True,
                        retry_after_s=10,
                    )

                if status_code >= 400:
                    dispatch_state = "before"
                    raise await refused_dispatch(
                        dispatch_thread_id,
                        request_key=dispatch_request_key,
                        status_code=status_code,
                        message="后台任务派发失败，请稍后重试。",
                        cleanup=not is_follow_up,
                    )

                # Read authoritative run record by request_key so task_id and run_id
                # always reflect the actual DB run (even if dedup adopted an earlier run).
                actual_run = await tl_db.find_run_by_request_key(dispatch_request_key)
                if (
                    actual_run is not None
                    and str(actual_run.get("user_id") or "") == principal.user_id
                ):
                    resolved_tid = str(actual_run["conversation_thread_id"])
                    was_dedup = resolved_tid.lower() != dispatch_thread_id.lower()
                    if was_dedup:
                        if is_follow_up:
                            dispatch_state = "before"
                            raise McpToolError(
                                "conflict",
                                "该 idempotency_key 已绑定其他对话，请更换新的 idempotency_key。",
                                retryable=False,
                            )
                        dispatch_state = "before"
                        result_payload = await _resolve_existing_research_receipt(
                            actual_run,
                            user_id=principal.user_id,
                        )
                    else:
                        resolved_rid: str | None = str(
                            actual_run["conversation_response_id"]
                        )
                        result_payload = {
                            "task_id": resolved_tid,
                            "run_id": resolved_rid,
                            "workspace_id": target_ws_id,
                            "role": role,
                            "status": "running",
                            "deduplicated": False,
                            "poll_after_s": 30,
                            "dalton_url": _thread_url(resolved_tid),
                        }
                else:
                    resolved_tid = str(resp_data.get("thread_id") or dispatch_thread_id)
                    resolved_rid = (
                        str(resp_data["run_id"])
                        if resp_data.get("run_id") is not None
                        else None
                    )
                    result_payload = {
                        "task_id": resolved_tid,
                        "run_id": resolved_rid,
                        "workspace_id": target_ws_id,
                        "role": role,
                        "status": "running",
                        "deduplicated": False,
                        "poll_after_s": 30,
                        "dalton_url": _thread_url(resolved_tid),
                    }
                await _idem_complete(
                    idem_key,
                    result_payload,
                    ttl_seconds=_remaining_ttl(),
                )
                return result_payload
            except BaseException as exc:
                keep_lock = dispatch_state == "sent" or (
                    dispatch_state == "in_flight"
                    and isinstance(
                        exc,
                        (asyncio.CancelledError, TimeoutError, httpx.TimeoutException),
                    )
                )
                if not keep_lock:
                    await _idem_release(idem_key, lock_token)
                raise

        return await run_tool(
            "submit_research_task",
            scope="agent:run",
            kind="task",
            args_summary=_audit_args(
                "submit_research_task",
                {
                    "workspace_id": ws_arg,
                    "thread_id": tid_arg,
                    "ticker": ticker_arg,
                    "has_idempotency_key": bool(idem_arg),
                    "prompt_summary": hash_text_for_audit(cleaned_prompt),
                },
            ),
            fn=_impl,
            defer_task_admission=True,
        )

    # 4b. cancel_task
    @server.tool(
        name="cancel_task",
        description=(
            "取消当前用户通过 MCP 提交、仍在运行中的研究任务回合。"
            "task_id 与提交时返回的 run_id 均为必填，只会停止指定回合，不影响其他回合或网页端排队消息。"
            "返回 cancelled、nothing_running 或 another_run_active。"
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def cancel_task(task_id: str, run_id: str) -> dict[str, Any]:
        tid = str(task_id or "").strip()
        rid = str(run_id or "").strip()

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            if not tid or not rid:
                raise McpToolError("invalid_argument", "task_id 与 run_id 均为必填。")
            await require_own_thread(principal, tid)
            if not _is_valid_uuid(rid):
                raise McpToolError("not_found", "任务回合不存在或无权访问。")

            norm_tid = str(UUID(tid))
            norm_rid = str(UUID(rid))
            run = await tl_db.get_run(norm_rid)
            if not isinstance(run, dict) or not _is_mcp_submitted_run(
                run, thread_id=norm_tid, user_id=principal.user_id
            ):
                raise McpToolError("not_found", "任务回合不存在或无权访问。")

            if not is_live(run.get("status")):
                active = await tl_db.get_active_run(norm_tid)
                if (
                    active is not None
                    and str(active.get("conversation_response_id") or "").lower()
                    != norm_rid.lower()
                ):
                    cancel_status = "another_run_active"
                    message = "该对话已有其他回合在运行，指定的回合已不在运行中，未取消任何任务。"
                else:
                    cancel_status = "nothing_running"
                    message = "该回合当前未在运行，无需取消。"
                return {
                    "task_id": norm_tid,
                    "run_id": norm_rid,
                    "status": cancel_status,
                    "cancelled": False,
                    "message": message,
                    "dalton_url": _thread_url(norm_tid),
                }

            outcome = await cancel_workflow(norm_tid, norm_rid, by="agent")
            if outcome.get("cancelled"):
                cancel_status = "cancelled"
                message = "已请求停止该任务，后台将在当前步骤结束后停止。"
            else:
                active = await tl_db.get_active_run(norm_tid)
                if (
                    active is not None
                    and str(active.get("conversation_response_id") or "").lower()
                    != norm_rid.lower()
                ):
                    cancel_status = "another_run_active"
                    message = "该对话已有其他回合在运行，指定的回合已不在运行中，未取消任何任务。"
                else:
                    cancel_status = "nothing_running"
                    message = "该回合当前未在运行，无需取消。"

            return {
                "task_id": norm_tid,
                "run_id": norm_rid,
                "status": cancel_status,
                "cancelled": bool(outcome.get("cancelled")),
                "message": message,
                "dalton_url": _thread_url(norm_tid),
            }

        return await run_tool(
            "cancel_task",
            scope="agent:run",
            kind="read",
            args_summary=_audit_args(
                "cancel_task",
                {"task_id": tid, "run_id": rid},
            ),
            fn=_impl,
        )

    # 5. get_task_status
    @server.tool(
        name="get_task_status",
        description=(
            "查询异步研究任务的状态（running / interrupted / completed / failed / stopped）、耗时与活跃子任务。"
            "省略 run_id 时查看最新回合，传入 run_id 时只查询该回合；interrupted 表示等待用户在网页端确认。"
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def get_task_status(
        task_id: str,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        tid = str(task_id or "").strip()
        rid_arg = str(run_id).strip() if run_id else None

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            if not _is_valid_uuid(tid):
                raise McpToolError("not_found", "任务不存在或无权访问。")
            await require_thread_access(tid, principal.user_id)
            thread = await conv_db.get_thread_by_id(tid)
            workspace_id = (
                str(thread["workspace_id"])
                if thread and thread.get("workspace_id")
                else None
            )

            runtime: dict[str, Any] = {}
            if rid_arg is not None:
                target_run = await _resolve_target_run(tid, rid_arg)
                assert target_run is not None
                target_rid: str | None = str(target_run["conversation_response_id"])
                raw_status = to_public(
                    target_run.get("status"),
                    cancel_requested_at=target_run.get("cancel_requested_at"),
                )
                mapped = _map_task_status(raw_status)
                if mapped == "running":
                    runtime = await read_thread_runtime_status(
                        tid, user_id=principal.user_id
                    )
            else:
                runtime = await read_thread_runtime_status(
                    tid, user_id=principal.user_id
                )
                target_run = await tl_db.get_latest_attempt(tid)
                target_rid = (
                    str(runtime["run_id"])
                    if runtime.get("run_id")
                    else (
                        str(target_run["conversation_response_id"])
                        if target_run and target_run.get("conversation_response_id")
                        else None
                    )
                )
                mapped = _map_task_status(runtime.get("status"))

            elapsed_s = _compute_elapsed_s(target_run, mapped_status=mapped)
            runtime_matches = (
                bool(runtime)
                and (
                    rid_arg is None
                    or str(runtime.get("run_id") or "").lower()
                    == (target_rid or "").lower()
                )
            )

            active_subagents: list[dict[str, str]] = []
            if runtime_matches:
                for sub in runtime.get("active_tasks") or []:
                    if isinstance(sub, dict):
                        active_subagents.append(
                            {
                                "name": str(
                                    sub.get("name")
                                    or sub.get("subagent_type")
                                    or sub.get("task_id")
                                    or "subagent"
                                ),
                                "status": str(sub.get("status") or "running"),
                            }
                        )

            progress_stage: str | None = None
            progress = runtime.get("progress") if runtime_matches else None
            if isinstance(progress, dict) and progress.get("stage"):
                progress_stage = str(progress["stage"])
            elif target_run and isinstance(target_run.get("metadata"), dict):
                stage = target_run["metadata"].get("progress_stage")
                if stage:
                    progress_stage = str(stage)

            return {
                "task_id": tid,
                "run_id": target_rid,
                "workspace_id": workspace_id,
                "status": mapped,
                "elapsed_s": elapsed_s,
                "active_subagents": active_subagents,
                "progress_stage": progress_stage,
                "dalton_url": _thread_url(tid),
            }

        return await run_tool(
            "get_task_status",
            scope="agent:read",
            kind="read",
            args_summary=_audit_args(
                "get_task_status",
                {"task_id": tid, "run_id": rid_arg},
            ),
            fn=_impl,
        )

    # 6. get_task_result
    @server.tool(
        name="get_task_result",
        description=(
            "读取异步研究任务指定回合的正文答复（支持 offset_chars / max_chars 分段续读）。"
            "省略 run_id 时读取最新回合，传入 run_id 时状态、正文与分页均取自该回合；"
            "若指定回合已被网页重试取代，只返回状态、空正文并附 superseded_by_retry: true。"
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def get_task_result(
        task_id: str,
        offset_chars: int = 0,
        max_chars: int = DEFAULT_SLICE_CHARS,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        tid = str(task_id or "").strip()
        rid_arg = str(run_id).strip() if run_id else None

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            if not _is_valid_uuid(tid):
                raise McpToolError("not_found", "任务不存在或无权访问。")
            await require_thread_access(tid, principal.user_id)

            target_run = await _resolve_target_run(tid, rid_arg)
            if target_run is not None:
                target_rid: str | None = str(target_run["conversation_response_id"])
                raw_status = to_public(
                    target_run.get("status"),
                    cancel_requested_at=target_run.get("cancel_requested_at"),
                )
                mapped = _map_task_status(raw_status)
                if mapped == "running":
                    running_payload: dict[str, Any] = {
                        "task_id": tid,
                        "run_id": target_rid,
                        "status": "running",
                        "message": "任务仍在运行中，请勿循环轮询，稍后在下一轮对话再查。",
                        "answer_slice": "",
                        "offset_chars": 0,
                        "next_offset_chars": None,
                        "truncated": False,
                        "dalton_url": _thread_url(tid),
                    }
                    if has_capability(CapabilityId.CHANNEL_GATEWAY):
                        running_payload["deliverables"] = []
                    return running_payload
                deliverables = _extract_deliverables(target_run)
                if rid_arg is not None and await _is_run_superseded_by_retry(
                    tid, target_run
                ):
                    superseded_payload: dict[str, Any] = {
                        "task_id": tid,
                        "run_id": target_rid,
                        "status": mapped,
                        "superseded_by_retry": True,
                        "answer_slice": "",
                        "offset_chars": 0,
                        "next_offset_chars": None,
                        "truncated": False,
                        "total_chars": 0,
                        "dalton_url": _thread_url(tid),
                    }
                    return superseded_payload
                full_answer = await _read_run_answer_text(tid, target_run)
            else:
                output = await extract_text_from_thread(tid, turns=1)
                if output is None:
                    raise McpToolError("not_found", "任务不存在或无权访问。")
                target_rid = None
                mapped = _map_task_status(output.status)
                if mapped == "running":
                    running_payload = {
                        "task_id": tid,
                        "run_id": target_rid,
                        "status": "running",
                        "message": "任务仍在运行中，请勿循环轮询，稍后在下一轮对话再查。",
                        "answer_slice": "",
                        "offset_chars": 0,
                        "next_offset_chars": None,
                        "truncated": False,
                        "dalton_url": _thread_url(tid),
                    }
                    if has_capability(CapabilityId.CHANNEL_GATEWAY):
                        running_payload["deliverables"] = []
                    return running_payload
                full_answer = output.answer if output.answer else output.text
                deliverables = [] if has_capability(CapabilityId.CHANNEL_GATEWAY) else None

            sliced = slice_text(
                full_answer, offset_chars=offset_chars, max_chars=max_chars
            )
            payload: dict[str, Any] = {
                "task_id": tid,
                "run_id": target_rid,
                "status": mapped,
                "answer_slice": sliced["slice"],
                "offset_chars": sliced["offset_chars"],
                "next_offset_chars": sliced["next_offset_chars"],
                "truncated": sliced["truncated"],
                "total_chars": sliced["total_chars"],
                "dalton_url": _thread_url(tid),
            }
            if deliverables is not None:
                payload["deliverables"] = deliverables
            return payload

        return await run_tool(
            "get_task_result",
            scope="agent:read",
            kind="read",
            args_summary=_audit_args(
                "get_task_result",
                {
                    "task_id": tid,
                    "run_id": rid_arg,
                    "offset_chars": offset_chars,
                    "max_chars": max_chars,
                },
            ),
            fn=_impl,
        )

    # 7. list_reports_and_cards
    @server.tool(
        name="list_reports_and_cards",
        description="列出当前用户有权限查看的已发布报告（publication）、结论卡（verdict）及监控面板/共享文档（monitor）。",
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def list_reports_and_cards(
        kind: Literal["all", "publication", "verdict", "monitor"] = "all",
        ticker: str | None = None,
        query: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        safe_limit = max(1, min(int(limit), 50))
        safe_offset = max(0, int(offset))
        ticker_filter = str(ticker).strip().upper() if ticker else None
        query_filter = str(query).strip().lower() if query else None

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            return await list_visible_reports_and_cards(
                user_id=principal.user_id,
                kind=kind,
                ticker=ticker_filter,
                query=query_filter,
                limit=safe_limit,
                offset=safe_offset,
            )

        return await run_tool(
            "list_reports_and_cards",
            scope="agent:read",
            kind="read",
            args_summary=_audit_args(
                "list_reports_and_cards",
                {
                    "kind": kind,
                    "ticker_summary": hash_text_for_audit(ticker_filter)
                    if ticker_filter
                    else None,
                    "query_summary": hash_text_for_audit(query_filter)
                    if query_filter
                    else None,
                    "limit": safe_limit,
                    "offset": safe_offset,
                },
            ),
            fn=_impl,
        )

    # 8. read_report_or_card
    @server.tool(
        name="read_report_or_card",
        description="读取已发布报告、结论卡或监控/共享文档内容；支持按 Markdown 章节（section）或 offset_chars 分段续读。",
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def read_report_or_card(
        item_id: str,
        section: str | None = None,
        offset_chars: int = 0,
        max_chars: int = DEFAULT_SLICE_CHARS,
    ) -> dict[str, Any]:
        raw_item_id = str(item_id or "").strip()
        section_arg = str(section).strip() if section else None

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            return await read_visible_report_or_card(
                user_id=principal.user_id,
                item_id=raw_item_id,
                section=section_arg,
                offset_chars=offset_chars,
                max_chars=max_chars,
            )

        return await run_tool(
            "read_report_or_card",
            scope="agent:read",
            kind="read",
            args_summary=_audit_args(
                "read_report_or_card",
                {
                    "item_id": raw_item_id,
                    "section_summary": hash_text_for_audit(section_arg)
                    if section_arg
                    else None,
                    "offset_chars": offset_chars,
                    "max_chars": max_chars,
                },
            ),
            fn=_impl,
        )

    # 9. list_automations
    @server.tool(
        name="list_automations",
        description="列出当前用户本人的个人自动化任务（不含公司级或数据脚本自动化）。",
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def list_automations(
        status: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        safe_limit = max(1, min(int(limit), 50))
        status_arg = str(status).strip() if status else None

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            uid = principal.user_id
            rows, _total = await auto_db.list_automations(
                uid,
                status=status_arg,
                limit=safe_limit,
                offset=0,
                include_deleted=False,
            )
            items: list[dict[str, Any]] = []
            for a in rows:
                aid = str(a.get("automation_id") or "")
                if not aid or aid.startswith("data:"):
                    continue
                if str(a.get("user_id") or "") != uid:
                    continue
                if str(a.get("scope") or "").strip().lower() == "company":
                    continue
                items.append(
                    {
                        "automation_id": aid,
                        "name": str(a.get("name") or ""),
                        "schedule_desc": _schedule_desc(a),
                        "status": str(a.get("status") or ""),
                        "next_run_at": _iso(a.get("next_run_at")),
                        "last_run_status": _last_run_status(a),
                        "dalton_url": _automation_url(aid),
                    }
                )
            return {"items": items}

        return await run_tool(
            "list_automations",
            scope="agent:read",
            kind="read",
            args_summary=_audit_args(
                "list_automations", {"status": status_arg, "limit": safe_limit}
            ),
            fn=_impl,
        )

    # 10. run_automation
    @server.tool(
        name="run_automation",
        description="立即异步触发当前用户本人的一条个人自动化任务并返回 execution_id 与 task_id（支持 idempotency_key 去重）。",
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def run_automation(
        automation_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        aid = str(automation_id or "").strip()
        idem_arg = str(idempotency_key).strip() if idempotency_key else None

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            uid = principal.user_id

            if not aid or aid.startswith("data:") or not _is_valid_uuid(aid):
                raise McpToolError("not_found", "自动化任务不存在或无权访问。")

            auto = await auto_db.get_automation(aid, uid)
            if (
                auto is None
                or str(auto.get("user_id") or "") != uid
                or str(auto.get("scope") or "").strip().lower() == "company"
            ):
                raise McpToolError("not_found", "自动化任务不存在或无权访问。")

            idem_key = _compute_request_key(
                user_id=uid,
                tool_name="run_automation",
                idempotency_key=idem_arg,
                implicit_parts=(aid,),
            )
            accepted_mono = time.monotonic()

            def _remaining_ttl() -> int:
                return max(1, int(_IDEM_TTL_SECONDS - (time.monotonic() - accepted_mono)))

            idem_state, cached, lock_token = await _idem_acquire(idem_key)
            if idem_state == "hit" and cached is not None:
                return {**cached, "deduplicated": True}
            if idem_state == "pending":
                raise McpToolError(
                    "conflict",
                    "相同自动化任务正在处理中，请稍后使用同一 idempotency_key 重试。",
                    retryable=True,
                    retry_after_s=5,
                )

            dispatch_state: Literal["before", "in_flight", "sent"] = "before"
            try:
                existing_exec_id = await _idem_get_execution_id(idem_key)
                if existing_exec_id:
                    exec_thread_id = await _read_execution_thread_id(
                        existing_exec_id, aid
                    )
                    if exec_thread_id:
                        payload = {
                            "automation_id": aid,
                            "execution_id": existing_exec_id,
                            "thread_id": exec_thread_id,
                            "task_id": exec_thread_id,
                            "status": "running",
                            "deduplicated": True,
                            "dalton_url": _thread_url(exec_thread_id),
                        }
                        await _idem_complete(
                            idem_key, payload, ttl_seconds=_remaining_ttl()
                        )
                        return payload
                    await _idem_release(idem_key, lock_token)
                    return {
                        "automation_id": aid,
                        "execution_id": existing_exec_id,
                        "thread_id": None,
                        "task_id": None,
                        "status": "starting",
                        "deduplicated": True,
                        "dalton_url": _automation_url(aid),
                    }

                try:
                    user_tier = await get_user_tier(uid)
                except Exception:
                    user_tier = "external"

                async with task_dispatch_admission(
                    user_id=uid,
                    user_tier=user_tier,
                ):
                    await enforce_maintenance_admission_for_automation(aid, user_id=uid)
                    dispatch_state = "in_flight"
                    res = await automation_lifecycle.trigger_automation(aid, uid)
                    dispatch_state = "sent"

                execution_id = str(res.get("execution_id") or "")
                if execution_id:
                    await _idem_record_execution_id(
                        idem_key,
                        execution_id,
                        ttl_seconds=(
                            _IDEM_EXEC_TTL_SECONDS if idem_arg else _remaining_ttl()
                        ),
                    )
                exec_thread_id = await _read_execution_thread_id(execution_id, aid)
                thread_id = exec_thread_id or (str(res.get("thread_id") or "") or None)

                if not thread_id:
                    await _idem_release(idem_key, lock_token)
                    return {
                        "automation_id": aid,
                        "execution_id": execution_id,
                        "thread_id": None,
                        "task_id": None,
                        "status": "starting",
                        "deduplicated": False,
                        "dalton_url": _automation_url(aid),
                    }

                payload = {
                    "automation_id": aid,
                    "execution_id": execution_id,
                    "thread_id": thread_id,
                    "task_id": thread_id,
                    "status": "running",
                    "deduplicated": False,
                    "dalton_url": _thread_url(thread_id),
                }
                await _idem_complete(idem_key, payload, ttl_seconds=_remaining_ttl())
                return payload
            except BaseException as exc:
                keep_lock = dispatch_state == "sent" or (
                    dispatch_state == "in_flight"
                    and isinstance(
                        exc,
                        (asyncio.CancelledError, TimeoutError, httpx.TimeoutException),
                    )
                )
                if not keep_lock:
                    await _idem_release(idem_key, lock_token)
                raise

        return await run_tool(
            "run_automation",
            scope="agent:run",
            kind="task",
            args_summary=_audit_args(
                "run_automation",
                {
                    "automation_id": aid,
                    "has_idempotency_key": bool(idem_arg),
                },
            ),
            fn=_impl,
            defer_task_admission=True,
        )

    # 11. get_automation_runs
    @server.tool(
        name="get_automation_runs",
        description="查看当前用户本人指定自动化任务的近期执行记录，并可附带最新一次运行的输出摘要。",
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def get_automation_runs(
        automation_id: str,
        limit: int = 10,
        include_latest_output: bool = True,
    ) -> dict[str, Any]:
        aid = str(automation_id or "").strip()
        safe_limit = max(1, min(int(limit), 20))

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            uid = principal.user_id

            if not aid or aid.startswith("data:") or not _is_valid_uuid(aid):
                raise McpToolError("not_found", "自动化任务不存在或无权访问。")

            auto = await auto_db.get_automation(aid, uid)
            if (
                auto is None
                or str(auto.get("user_id") or "") != uid
                or str(auto.get("scope") or "").strip().lower() == "company"
            ):
                raise McpToolError("not_found", "自动化任务不存在或无权访问。")

            rows, _has_more = await exec_db.list_executions(
                uid,
                automation_id=aid,
                limit=safe_limit,
                offset=0,
            )

            executions: list[dict[str, Any]] = []
            for idx, r in enumerate(rows):
                eid = str(r.get("automation_execution_id") or "")
                tid = (
                    str(r["conversation_thread_id"])
                    if r.get("conversation_thread_id")
                    else None
                )
                preview: str | None = None
                if idx == 0 and include_latest_output:
                    raw_excerpt = str(r.get("result_excerpt") or "").strip()
                    if not raw_excerpt and tid:
                        try:
                            out = await extract_text_from_thread(tid, turns=1)
                            if out is not None:
                                raw_excerpt = (out.answer or out.text or "").strip()
                        except Exception:
                            raw_excerpt = ""
                    if raw_excerpt:
                        preview = raw_excerpt[:_AUTOMATION_PREVIEW_MAX_CHARS]
                executions.append(
                    {
                        "execution_id": eid,
                        "status": str(r.get("status") or ""),
                        "started_at": _iso(r.get("started_at") or r.get("scheduled_at")),
                        "completed_at": _iso(r.get("completed_at")),
                        "thread_id": tid,
                        "output_preview": preview,
                        "dalton_url": _thread_url(tid) if tid else _automation_url(aid),
                    }
                )
            return {
                "automation_id": aid,
                "executions": executions,
            }

        return await run_tool(
            "get_automation_runs",
            scope="agent:read",
            kind="read",
            args_summary=_audit_args(
                "get_automation_runs",
                {
                    "automation_id": aid,
                    "limit": safe_limit,
                    "include_latest_output": bool(include_latest_output),
                },
            ),
            fn=_impl,
        )

    # 12. get_watchlist
    @server.tool(
        name="get_watchlist",
        description="读取当前用户本人的自选股与关注列表（含标的、市场与个人备注）。",
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def get_watchlist(watchlist_id: str | None = None) -> dict[str, Any]:
        wl_arg = str(watchlist_id).strip() if watchlist_id else None

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            uid = principal.user_id
            reject_company_system_auth(uid)

            def _map_coverage_item(comp: dict[str, Any]) -> dict[str, Any]:
                return {
                    "symbol": str(comp.get("ticker") or comp.get("symbol") or ""),
                    "market": str(comp.get("market") or comp.get("exchange") or ""),
                    "name": str(comp.get("name") or comp.get("ticker") or ""),
                    "notes": str(comp.get("notes") or comp.get("thesis_note") or ""),
                }

            if wl_arg and wl_arg.lower() not in ("core", "watch", "radar"):
                wl = await watchlist_db.get_watchlist(wl_arg, uid)
                if wl is None:
                    raise McpToolError("not_found", "关注列表不存在或无权访问。")
                items = await watchlist_db.get_watchlist_items(wl_arg, uid)
                return {
                    "watchlists": [
                        {
                            "watchlist_id": str(wl["watchlist_id"]),
                            "name": str(wl.get("name") or ""),
                            "items": [
                                {
                                    "symbol": str(it.get("symbol") or ""),
                                    "market": str(
                                        it.get("exchange") or it.get("instrument_type") or ""
                                    ),
                                    "name": str(it.get("name") or it.get("symbol") or ""),
                                    "notes": str(it.get("notes") or ""),
                                }
                                for it in items
                            ],
                        }
                    ]
                }

            summary = await coverage_service.list_user_coverage_summary(uid)
            tier_names = (
                [wl_arg.lower()] if wl_arg else ["core", "watch", "radar"]
            )
            watchlists_out: list[dict[str, Any]] = []
            for tname in tier_names:
                comps = summary.get(tname) or []
                if comps or wl_arg:
                    watchlists_out.append(
                        {
                            "watchlist_id": tname,
                            "name": tname,
                            "items": [
                                _map_coverage_item(c)
                                for c in comps
                                if isinstance(c, dict)
                            ],
                        }
                    )

            if not watchlists_out and not wl_arg:
                db_lists = await watchlist_db.get_user_watchlists(uid)
                for wl in db_lists:
                    wl_id = str(wl["watchlist_id"])
                    db_items = await watchlist_db.get_watchlist_items(wl_id, uid)
                    watchlists_out.append(
                        {
                            "watchlist_id": wl_id,
                            "name": str(wl.get("name") or ""),
                            "items": [
                                {
                                    "symbol": str(it.get("symbol") or ""),
                                    "market": str(
                                        it.get("exchange") or it.get("instrument_type") or ""
                                    ),
                                    "name": str(it.get("name") or it.get("symbol") or ""),
                                    "notes": str(it.get("notes") or ""),
                                }
                                for it in db_items
                            ],
                        }
                    )

            return {"watchlists": watchlists_out}

        return await run_tool(
            "get_watchlist",
            scope="agent:read",
            kind="read",
            args_summary=_audit_args("get_watchlist", {"watchlist_id": wl_arg}),
            fn=_impl,
        )

    # 13. get_portfolio
    @server.tool(
        name="get_portfolio",
        description="读取当前用户本人的持仓明细（含标的、数量、成本、市值估算、权重与备注）。",
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def get_portfolio() -> dict[str, Any]:
        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            rows = await portfolio_db.get_user_portfolio(principal.user_id)

            raw_values: list[float | None] = []
            latest_updated: str | None = None
            for r in rows:
                qty = _to_float(r.get("quantity"))
                avg = _to_float(r.get("average_cost"))
                mv = round(qty * avg, 4) if qty is not None and avg is not None else None
                raw_values.append(mv)
                upd = _iso(r.get("updated_at") or r.get("created_at"))
                if upd and (latest_updated is None or upd > latest_updated):
                    latest_updated = upd

            total_mv = sum(v for v in raw_values if v is not None and v > 0)
            holdings: list[dict[str, Any]] = []
            for r, mv in zip(rows, raw_values, strict=True):
                weight = (
                    round((mv / total_mv) * 100.0, 2)
                    if mv is not None and total_mv > 0
                    else None
                )
                holdings.append(
                    {
                        "symbol": str(r.get("symbol") or ""),
                        "name": str(r.get("name") or r.get("symbol") or ""),
                        "quantity": _to_float(r.get("quantity")),
                        "avg_cost": _to_float(r.get("average_cost")),
                        "market_value": mv,
                        "weight_pct": weight,
                        "notes": str(r.get("notes") or ""),
                    }
                )
            return {
                "holdings": holdings,
                "updated_at": latest_updated,
            }

        return await run_tool(
            "get_portfolio",
            scope="agent:read",
            kind="read",
            args_summary=_audit_args("get_portfolio", {}),
            fn=_impl,
        )


__all__ = [
    "list_visible_reports_and_cards",
    "read_visible_report_or_card",
    "read_visible_workspace_file",
    "register_agent_tools",
    "stamp_origin",
]
