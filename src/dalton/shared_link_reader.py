"""Single-source reader for shared links (``/a/<code>``, ``/s/<code>``, ``/s/<code>?path=<rel>``, ``/shared/<code>``, ``/m/<slug>``).

Reused by:
- Analyst ``colleague_workspace(action="read_share_link", link=...)`` (dual-user verification + outbound block)
- Chief of Staff ``agent_output(thread_id=<share link>)`` (caller verification)
- MCP gateway ``read_report_or_card`` (shared document comments + regular-share HTML routing)

All access denials and missing links return the same uniform message
(``SHARE_LINK_NOT_FOUND_MESSAGE``). Never fetches external websites.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping, Sequence
import logging
from pathlib import Path
import re
from typing import Any, Literal
from urllib.parse import parse_qs, quote, urlsplit

from fastapi import HTTPException

from src.dalton.mcp_gateway.guards import DEFAULT_SLICE_CHARS, slice_text
from src.dalton.mcp_gateway.shared import dalton_url
from src.dalton.monitors import db as monitor_db
from src.dalton.monitors import shared_documents
from src.dalton.monitors.models import is_monitor_panel_entry
from src.dalton.monitors.permissions import (
    can_view_monitor,
    is_monitor_capability_enabled,
)
from src.dalton.settings import (
    get_dalton_frontend_url,
    get_dalton_public_app_url,
    get_dalton_trusted_app_origins,
    get_mcp_public_url_override,
)
from src.dalton.share_redaction import (
    _is_main_channel,
    build_public_replay_response,
    extract_main_turn_confirmed_posts,
    prepare_public_thread_metadata,
    strip_embedded_context_blocks,
)
from src.dalton.shared_comments import agent as comment_agent
from src.dalton.shared_comments import db as comments_db
from src.server.app import public as public_app
from src.server.app import share_access
from src.server.app import share_files as share_files_app
from src.server.app.workspace_files.serve import _has_traversal
from src.server.database import artifacts as artifacts_db
from src.server.database.share_codes import is_share_code
from src.server.database.share_links import KIND_APP, KIND_DRIVE, KIND_FILE
from src.server.models.chat_attachment import declared_type
from src.server.services import account as account_service
from src.server.services import member_grants
from src.server.services.drive import extract as drive_extract
from src.utils.document_text import child as document_child, read_document
from src.server.services.history.committed import _posts as extract_confirmed_posts
from src.server.services.served_paths import is_text_content_type, is_utf8
from src.server.services.workspace_file_containment import contained_relative_path
from src.server.services.workspace_files import previous_dir_names_of
from src.server.utils.secret_redactor import (
    get_redactor,
    get_vault_secrets_for_redaction,
)

logger = logging.getLogger(__name__)

SHARE_LINK_NOT_FOUND_MESSAGE = "分享链接不存在或无权访问。"
DEFAULT_COMMENTS_SLICE_CHARS = 8_000

ShareLinkHint = Literal["code", "thread", "monitor"]

_THREAD_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_LINK_PATH_RE = re.compile(
    r"^/(?P<kind>a|s|shared|m|monitors)/(?P<token>[^/?#]+)/?$",
    re.IGNORECASE,
)


class ShareLinkReadError(Exception):
    """Raised when a share link cannot be parsed, found, or viewed."""

    def __init__(self, message: str = SHARE_LINK_NOT_FOUND_MESSAGE) -> None:
        super().__init__(message)
        self.message = message


def _allowed_site_netlocs(
    extra_origins: Iterable[str] | None = None,
) -> frozenset[str]:
    candidates: list[str] = [
        get_dalton_public_app_url(),
        get_dalton_frontend_url(),
        get_mcp_public_url_override(),
        *get_dalton_trusted_app_origins(),
    ]
    if extra_origins:
        candidates.extend(extra_origins)
    netlocs: set[str] = set()
    for raw in candidates:
        clean = str(raw or "").strip()
        if not clean:
            continue
        parsed = urlsplit(clean if "://" in clean else f"https://{clean}")
        if parsed.netloc:
            netlocs.add(parsed.netloc.lower())
    return frozenset(netlocs)


def parse_share_link(
    raw: str | None,
    *,
    allowed_origins: Iterable[str] | None = None,
) -> tuple[ShareLinkHint, str, str | None] | None:
    """Parse a same-site share URL, relative path, or bare share code.

    Returns ``(hint, token, file_path)`` where ``hint`` is ``"code"`` (``/a/``,
    ``/shared/``, or bare file share code), ``"thread"`` (``/s/`` or bare thread
    token), or ``"monitor"`` (``/m/``, ``/monitors/``). For ``/s/<code>?path=<rel>``
    (or ``/shared/<code>?path=<rel>`` pointing at a thread), ``file_path`` carries
    the requested relative path. Returns ``None`` for external sites,
    protocol-relative URLs (``//host/...``), or unrecognized paths.
    """
    text = str(raw or "").strip()
    if not text or text.startswith("//"):
        return None
    query = ""
    if text.startswith(("http://", "https://")):
        parts = urlsplit(text)
        netloc = parts.netloc.lower()
        if not netloc:
            return None
        allowed = _allowed_site_netlocs(allowed_origins)
        if allowed:
            if netloc not in allowed:
                return None
        else:
            host = (parts.hostname or "").lower()
            if host not in ("localhost", "127.0.0.1", "::1"):
                return None
        path = parts.path
        query = parts.query
    elif text.startswith("/"):
        parts = urlsplit(text)
        path = parts.path
        query = parts.query
    elif "/" in text or ":" in text:
        return None
    else:
        if is_share_code(text):
            return ("code", text, None)
        if _THREAD_TOKEN_RE.match(text):
            return ("thread", text, None)
        return None

    match = _LINK_PATH_RE.match(path)
    if not match:
        return None
    kind = match.group("kind").lower()
    token = match.group("token").strip()
    if not token or ".." in token:
        return None

    file_path: str | None = None
    if query and kind in ("s", "shared"):
        vals = parse_qs(query, keep_blank_values=False).get("path")
        if vals:
            candidate = vals[0].strip()
            if not candidate or candidate.startswith("/") or _has_traversal(candidate):
                return None
            file_path = candidate

    if kind in ("m", "monitors"):
        return ("monitor", token, None)
    if kind == "s":
        return ("thread", token, file_path) if _THREAD_TOKEN_RE.match(token) else None
    if file_path is not None:
        return ("thread", token, file_path) if (kind == "shared" and _THREAD_TOKEN_RE.match(token)) else None
    if is_share_code(token):
        return ("code", token, None)
    if kind == "shared" and _THREAD_TOKEN_RE.match(token):
        return ("thread", token, None)
    return None


def is_share_link(
    raw: str | None,
    *,
    allowed_origins: Iterable[str] | None = None,
) -> bool:
    """True when *raw* looks like a same-site share link path or full share URL."""
    text = str(raw or "").strip()
    if not text:
        return False
    if text.startswith(("/", "http://", "https://")):
        return parse_share_link(text, allowed_origins=allowed_origins) is not None
    return False


def is_foreign_share_url(
    raw: str | None,
    *,
    allowed_origins: Iterable[str] | None = None,
) -> bool:
    """True when *raw* is an external or protocol-relative URL shaped like a share link."""
    text = str(raw or "").strip()
    if not text.startswith(("http://", "https://", "//")):
        return False
    if parse_share_link(text, allowed_origins=allowed_origins) is not None:
        return False
    parts = urlsplit(text)
    return bool(_LINK_PATH_RE.match(parts.path))


def _dedup_identities(identities: Sequence[str]) -> list[str]:
    return [uid for uid in dict.fromkeys(str(u or "").strip() for u in identities) if uid]


def _max_bytes_for_file(kind: str | None) -> int:
    if kind in ("html", "text"):
        return comment_agent._max_bytes_for_entry(kind)  # type: ignore[arg-type]
    if kind == "pdf":
        return drive_extract._max_input_bytes()
    return 0


def _too_large_note(file_path: str, mime_type: str, share_url: str) -> str:
    name = Path(file_path).name or file_path
    return f"文件「{name}」（{mime_type}）超过读取大小上限；请在分享页查看：{share_url}"


def _build_sliced_result(
    *,
    share_kind: Literal["file", "monitor", "thread"],
    title: str,
    url: str,
    body_text: str,
    offset_chars: int,
    max_chars: int,
    path: str | None = None,
    version_seq: int | None = None,
    file_kind: str | None = None,
    allow_files: bool | None = None,
    comments_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    sliced = slice_text(body_text, offset_chars=offset_chars, max_chars=max_chars)
    result: dict[str, Any] = {
        "share_kind": share_kind,
        "title": title,
        "url": url,
        "content": sliced["slice"],
        "offset_chars": sliced["offset_chars"],
        "next_offset_chars": sliced["next_offset_chars"],
        "truncated": sliced["truncated"],
        "total_chars": sliced["total_chars"],
    }
    if path is not None:
        result["path"] = path
    if version_seq is not None:
        result["version_seq"] = version_seq
    if file_kind is not None:
        result["file_kind"] = file_kind
    if allow_files is not None:
        result["allow_files"] = allow_files
    if comments_payload:
        result.update(comments_payload)
    return result


async def convert_bytes_to_text(
    *,
    file_path: str,
    content_type: str | None,
    raw: bytes,
    share_url: str,
) -> tuple[str, str]:
    """Convert raw file bytes to readable text according to extension/MIME type.

    Returns ``(text, file_kind)``. HTML/text reuse Round 5's ``decode_entry_text``;
    PDFs run in Drive's bounded subprocess extractor (``document_text.read_document``).
    Images, oversized files, and other non-text binaries return a descriptive note
    with *share_url*.
    """
    name = Path(file_path).name or file_path
    mime_type = declared_type(content_type, file_path)
    kind = comment_agent.classify_entry_file(file_path, content_type)
    cap = _max_bytes_for_file(kind)
    if cap and len(raw) > cap:
        return _too_large_note(file_path, mime_type, share_url), kind or "binary"

    if kind in ("html", "text"):
        try:
            text = await asyncio.to_thread(comment_agent.decode_entry_text, kind, raw)
        except HTTPException:
            return (
                f"无法按文本读取文件「{name}」（{mime_type}），请在分享页查看：{share_url}",
                "binary",
            )
        return text, kind

    if kind == "pdf":
        async with drive_extract._semaphore():
            status, extracted, _truncated = await read_document(
                "pdf",
                raw,
                text_cap=drive_extract.TEXT_CAP_BYTES,
                deadline=drive_extract.EXTRACT_DEADLINE_S,
            )
        if status == document_child.TOO_LARGE:
            return _too_large_note(file_path, mime_type, share_url), "pdf"
        if status != document_child.OK or not (extracted or "").strip():
            return (
                f"PDF 文件「{name}」未能提取出文本（可能是扫描件或解析失败）；请在分享页查看：{share_url}",
                "pdf",
            )
        return str(extracted), "pdf"

    return (
        f"文件「{name}」（{mime_type}）无法转为纯文本；请在分享页查看：{share_url}",
        kind or "binary",
    )


async def _convert_stored_file(
    stored: Any,
    *,
    entry_path: str,
    share_url: str,
) -> tuple[str, str]:
    kind = comment_agent.classify_entry_file(entry_path, stored.content_type)
    cap = _max_bytes_for_file(kind)
    if cap and int(getattr(stored, "byte_len", 0) or 0) > cap:
        mime_type = declared_type(stored.content_type, entry_path)
        return _too_large_note(entry_path, mime_type, share_url), kind or "binary"
    if kind in ("html", "text", "pdf"):
        raw = await comment_agent.read_stored_bytes(stored)
    else:
        raw = b""
    return await convert_bytes_to_text(
        file_path=entry_path,
        content_type=stored.content_type,
        raw=raw,
        share_url=share_url,
    )


async def read_entry_content_text(
    *,
    artifact_id: str,
    version_seq: int,
    entry_path: str,
    share_url: str,
) -> tuple[str, str]:
    """Read one published artifact entry file and convert it to readable text."""
    if not artifact_id or version_seq <= 0 or not entry_path:
        raise ShareLinkReadError()
    stored = await artifacts_db.get_version_file(artifact_id, int(version_seq), entry_path)
    if stored is None:
        raise ShareLinkReadError()
    return await _convert_stored_file(stored, entry_path=entry_path, share_url=share_url)


def format_comments_for_reading(comments: Sequence[Any]) -> str:
    """Render shared file comments into concise read-only text."""
    blocks: list[str] = []
    for c in comments:
        status_label = "已解决" if c.status == "resolved" else "未解决"
        creator = (str(c.created_by_name or "").strip()) or "已离开的成员"
        anchor = c.anchor if isinstance(c.anchor, dict) else {}
        quote_text = str(anchor.get("quote") or anchor.get("label") or "").strip()
        lines = [f"#{c.number} [{status_label}] {creator}"]
        if quote_text:
            lines.append(f"圈选：{quote_text}")
        for m in c.messages:
            formatted = comment_agent.format_comment_message(
                {
                    "author": m.author,
                    "body": m.body,
                    "written_by_name": m.written_by_name,
                    "run_status": m.run_status,
                    "run_error": m.run_error,
                }
            )
            if formatted is not None:
                who, body = formatted
                lines.append(f"- {who}：{body}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


async def read_commentable_document_comments_text(
    artifact_id: str,
    *,
    identities: Sequence[str],
    doc: Any | None = None,
) -> tuple[bool, str]:
    """Return ``(allowed, formatted_text)`` using the single ``resolve_commentable_shared_document`` rule.

    Returns ``(False, "")`` unless EVERY identity in *identities* is allowed to
    comment on *artifact_id*.
    """
    uids = _dedup_identities(identities)
    if not uids:
        return False, ""
    for uid in uids:
        if doc is None:
            commentable = await shared_documents.resolve_commentable_shared_document(
                artifact_id, uid
            )
        else:
            commentable = await shared_documents.resolve_commentable_shared_document(
                artifact_id, uid, doc=doc
            )
        if commentable is None:
            return False, ""
    comments = await comments_db.list_comments(artifact_id)
    return True, format_comments_for_reading(comments)


async def _read_shared_doc(
    doc: Any,
    identities: list[str],
    *,
    fallback_code: str = "",
    fallback_path: str | None = None,
    fallback_url: str | None = None,
    offset_chars: int,
    max_chars: int,
    comments_offset_chars: int,
    comments_max_chars: int,
    include_comments: bool,
) -> dict[str, Any]:
    # Stopped shares (visibility="own") are never readable via share links, even by the owner.
    if doc.visibility == "own" or int(doc.published_seq or 0) <= 0:
        raise ShareLinkReadError()
    for uid in identities:
        if not await shared_documents.can_view_shared_document(doc, uid):
            raise ShareLinkReadError()
    if doc.visibility == "public":
        policy_owner = doc.workspace_owner_user_id or doc.owner_user_id
        if not await account_service.serves_public_links(policy_owner):
            raise ShareLinkReadError()
    code = str(getattr(doc, "artifact_code", "") or fallback_code or "")
    share_url = (
        dalton_url(f"/a/{quote(code, safe='')}")
        if code
        else (fallback_url or dalton_url("/chat"))
    )
    version_seq = int(doc.published_seq)
    entry_path = await comments_db.get_published_entry_path(
        doc.artifact_id, version_seq, fallback=doc.entry_path or fallback_path
    )
    body_text, file_kind = await read_entry_content_text(
        artifact_id=doc.artifact_id,
        version_seq=version_seq,
        entry_path=entry_path,
        share_url=share_url,
    )
    comments_payload: dict[str, Any] | None = None
    if include_comments:
        can_comment, comments_text = await read_commentable_document_comments_text(
            doc.artifact_id, identities=identities, doc=doc
        )
        if can_comment:
            c_sliced = slice_text(
                comments_text,
                offset_chars=comments_offset_chars,
                max_chars=comments_max_chars,
            )
            comments_payload = {
                "comments": c_sliced["slice"],
                "comments_offset_chars": c_sliced["offset_chars"],
                "comments_next_offset_chars": c_sliced["next_offset_chars"],
                "comments_truncated": c_sliced["truncated"],
                "comments_total_chars": c_sliced["total_chars"],
            }
    return _build_sliced_result(
        share_kind="file",
        title=str(doc.title or Path(entry_path).name or code or doc.artifact_id),
        url=share_url,
        body_text=body_text,
        offset_chars=offset_chars,
        max_chars=max_chars,
        path=entry_path,
        version_seq=version_seq,
        file_kind=file_kind,
        comments_payload=comments_payload,
    )


async def _read_monitor(
    monitor: Any,
    identities: list[str],
    *,
    fallback_path: str | None = None,
    offset_chars: int,
    max_chars: int,
) -> dict[str, Any]:
    if (
        not is_monitor_panel_entry(monitor)
        or not is_monitor_capability_enabled(monitor)
        or int(monitor.effective_seq or 0) <= 0
    ):
        raise ShareLinkReadError()
    for uid in identities:
        if not await can_view_monitor(monitor, uid):
            raise ShareLinkReadError()
    version_seq = int(monitor.effective_seq)
    entry_path = str(monitor.entry_path or fallback_path or "")
    mon_url = dalton_url(f"/monitors/{quote(monitor.slug, safe='')}")
    body_text, file_kind = await read_entry_content_text(
        artifact_id=monitor.artifact_id,
        version_seq=version_seq,
        entry_path=entry_path,
        share_url=mon_url,
    )
    return _build_sliced_result(
        share_kind="monitor",
        title=str(monitor.title or monitor.slug),
        url=mon_url,
        body_text=body_text,
        offset_chars=offset_chars,
        max_chars=max_chars,
        path=entry_path,
        version_seq=version_seq,
        file_kind=file_kind,
    )


async def _try_read_monitor_for_code(
    code: str,
    identities: list[str],
    *,
    offset_chars: int,
    max_chars: int,
) -> dict[str, Any] | None:
    """Read the dashboard the share page would redirect to when ``resolve_link`` returns 404."""
    artifact_id = ""
    for uid in identities:
        redirect = await shared_documents.resolve_monitor_redirect_for_share_code(code, uid)
        if redirect is None:
            return None
        artifact_id = str(redirect["artifact_id"])
    monitor = await monitor_db.get_monitor_by_artifact_id(artifact_id)
    if monitor is None:
        return None
    return await _read_monitor(
        monitor,
        identities,
        offset_chars=offset_chars,
        max_chars=max_chars,
    )


async def _read_file_link(
    code: str,
    identities: list[str],
    *,
    offset_chars: int,
    max_chars: int,
    comments_offset_chars: int,
    comments_max_chars: int,
    include_comments: bool,
) -> dict[str, Any] | None:
    """Resolve ``/a/<code>`` (or ``/shared/<code>`` file link). Returns ``None`` if not a file link."""
    first_access = None
    outside_audience = False
    for idx, uid in enumerate(identities):
        try:
            access = await share_access.resolve_link(code, user_id=uid)
        except HTTPException as exc:
            if exc.status_code == 404:
                mon_res = await _try_read_monitor_for_code(
                    code,
                    identities,
                    offset_chars=offset_chars,
                    max_chars=max_chars,
                )
                if mon_res is not None:
                    return mon_res
            raise ShareLinkReadError() from None
        if access is None:
            return None
        if idx == 0:
            first_access = access
        # The page takes a workspace member outside the audience to the source file instead.
        if access.owner and access.place is not None and access.link.kind == KIND_FILE:
            outside_audience = True

    assert first_access is not None
    link = first_access.link
    if link.kind == KIND_APP or link.kind not in (KIND_FILE, KIND_DRIVE) or not link.artifact_id:
        raise ShareLinkReadError()

    artifact_id = str(link.artifact_id)
    doc = await shared_documents.get_shared_document_by_artifact_id(artifact_id)
    if doc is not None:
        return await _read_shared_doc(
            doc,
            identities,
            fallback_code=code,
            fallback_path=link.path,
            offset_chars=offset_chars,
            max_chars=max_chars,
            comments_offset_chars=comments_offset_chars,
            comments_max_chars=comments_max_chars,
            include_comments=include_comments,
        )

    monitor = await monitor_db.get_monitor_by_artifact_id(artifact_id)
    if monitor is not None and is_monitor_panel_entry(monitor):
        return await _read_monitor(
            monitor,
            identities,
            fallback_path=link.path,
            offset_chars=offset_chars,
            max_chars=max_chars,
        )

    # Plain upstream shared file (atomic share snapshot; supports Drive links).
    if outside_audience or not link.shared or link.artifact is None or int(link.artifact.shared_seq or 0) <= 0:
        raise ShareLinkReadError()
    version_seq = int(link.artifact.shared_seq)
    share_url = dalton_url(f"/a/{quote(code, safe='')}")
    entry_path = await comments_db.get_published_entry_path(
        artifact_id, version_seq, fallback=link.path
    )
    stored = await artifacts_db.get_shared_version_file(
        code=code,
        artifact_id=artifact_id,
        revision=int(link.revision),
        seq=version_seq,
        path=entry_path,
        members=(link.artifact.audience == "organization"),
    )
    if stored is None:
        raise ShareLinkReadError()
    body_text, file_kind = await _convert_stored_file(
        stored, entry_path=entry_path, share_url=share_url
    )
    return _build_sliced_result(
        share_kind="file",
        title=str(link.display_title or Path(entry_path).name or code),
        url=share_url,
        body_text=body_text,
        offset_chars=offset_chars,
        max_chars=max_chars,
        path=entry_path,
        version_seq=version_seq,
        file_kind=file_kind,
    )


async def _read_monitor_slug(
    slug: str,
    identities: list[str],
    *,
    offset_chars: int,
    max_chars: int,
    comments_offset_chars: int,
    comments_max_chars: int,
    include_comments: bool,
) -> dict[str, Any]:
    monitor = await monitor_db.get_monitor_by_slug(slug)
    if monitor is None:
        raise ShareLinkReadError()
    # If switched to regular share, read as shared document (attaching comments when allowed).
    doc = await shared_documents.get_shared_document_by_artifact_id(monitor.artifact_id)
    if doc is not None:
        return await _read_shared_doc(
            doc,
            identities,
            fallback_url=dalton_url(f"/monitors/{quote(monitor.slug, safe='')}"),
            offset_chars=offset_chars,
            max_chars=max_chars,
            comments_offset_chars=comments_offset_chars,
            comments_max_chars=comments_max_chars,
            include_comments=include_comments,
        )
    return await _read_monitor(
        monitor,
        identities,
        offset_chars=offset_chars,
        max_chars=max_chars,
    )


def _extract_user_message_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, dict) and item.get("type") == "text":
                txt = str(item.get("text") or "").strip()
                if txt:
                    parts.append(txt)
        return "\n".join(parts)
    return str(content or "").strip()


def _extract_steering_text(data: Mapping[str, Any]) -> str:
    raw_messages = data.get("messages")
    if not isinstance(raw_messages, list):
        return ""
    parts: list[str] = []
    for msg in raw_messages:
        if not isinstance(msg, Mapping):
            continue
        if msg.get("report_source") is not None:
            continue
        txt = str(msg.get("content") or "").strip()
        if txt:
            parts.append(txt)
    return "\n".join(parts)


def _format_turn_main_channel(entries: list[tuple[str, Any]]) -> list[str]:
    """Render one turn using the same main-channel visibility rules as ``share_redaction``."""
    confirmed_posts = extract_main_turn_confirmed_posts(entries)
    turn_has_posts = bool(confirmed_posts)
    confirmed_post_ids = {cid for cid, _ in confirmed_posts}

    cycles: list[list[tuple[str, Any]]] = []
    current_cycle: list[tuple[str, Any]] = []
    for entry in entries:
        kind = entry[0]
        if kind in ("user_message", "steering_delivered"):
            if current_cycle:
                cycles.append(current_cycle)
                current_cycle = []
        current_cycle.append(entry)
    if current_cycle:
        cycles.append(current_cycle)

    blocks: list[str] = []
    for cycle in cycles:
        body_start = 0
        if cycle and cycle[0][0] == "user_message":
            q = strip_embedded_context_blocks(
                _extract_user_message_text(cycle[0][1].get("content"))
            ).strip()
            if q:
                blocks.append(f"提问：\n{q}")
            body_start = 1
        elif cycle and cycle[0][0] == "steering_delivered":
            st = strip_embedded_context_blocks(_extract_steering_text(cycle[0][1])).strip()
            if st:
                blocks.append(f"追问：\n{st}")
            body_start = 1

        cycle_body = cycle[body_start:]
        if turn_has_posts:
            cycle_calls = [
                dict(c)
                for k, p in cycle_body
                if k == "tool_calls" and isinstance(p, Mapping) and isinstance(p.get("tool_calls"), list)
                for c in p["tool_calls"]
                if isinstance(c, Mapping)
            ]
            posted = extract_confirmed_posts(cycle_calls, confirmed_post_ids)
            ans = "\n\n".join(txt.strip() for _cid, txt in posted if txt and txt.strip())
        else:
            chunks: list[str] = []
            for k, p in cycle_body:
                if k == "message_chunk" and isinstance(p, Mapping):
                    chunk = p.get("content")
                    if isinstance(chunk, str) and chunk:
                        chunks.append(chunk)
            ans = "".join(chunks).strip()
        if ans:
            blocks.append(f"回答：\n{ans}")
    return blocks


async def _collect_replay_page(response: Any) -> tuple[list[str], dict[str, Any] | None]:
    """Consume one ``build_public_replay_response`` SSE page using main-channel visibility rules."""
    from src.dalton.fresh_eyes.stream import parse_sse_frame

    buffer = ""
    history_page: dict[str, Any] | None = None
    turn_order: list[Any] = []
    turns_entries: dict[Any, list[tuple[str, Any]]] = {}
    fallback_turn = 0

    def _append_entry(ti: Any, kind: str, payload: Mapping[str, Any]) -> None:
        if ti not in turns_entries:
            turn_order.append(ti)
            turns_entries[ti] = []
        turns_entries[ti].append((kind, payload))

    def _handle_block(block: str) -> None:
        nonlocal history_page, fallback_turn
        _eid, event_type, data = parse_sse_frame(block)
        if not isinstance(data, Mapping) or not data:
            return
        if event_type == "history_page":
            history_page = dict(data)
            return
        if event_type == "replay_done" or event_type == "fork_divider":
            return
        if not _is_main_channel(data.get("agent")):
            return
        ti = data.get("turn_index")
        if ti is None:
            if event_type == "user_message" and fallback_turn in turns_entries:
                fallback_turn += 1
            ti = fallback_turn

        if event_type in ("user_message", "steering_delivered", "tool_calls", "tool_call_result"):
            _append_entry(ti, event_type, data)
        elif event_type == "message_chunk":
            role = data.get("role")
            if role not in (None, "assistant"):
                return
            ctype = data.get("content_type")
            if ctype not in ("text", None):
                return
            _append_entry(ti, "message_chunk", data)

    iterator = response.body_iterator
    try:
        async for raw in iterator:
            piece = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            buffer += piece
            while "\n\n" in buffer:
                block, buffer = buffer.split("\n\n", 1)
                if block.strip():
                    _handle_block(block)
        if buffer.strip():
            _handle_block(buffer)
    finally:
        aclose = getattr(iterator, "aclose", None)
        if callable(aclose):
            await aclose()

    blocks: list[str] = []
    for ti in turn_order:
        blocks.extend(_format_turn_main_channel(turns_entries[ti]))
    return blocks, history_page


async def _verify_thread_access(
    share_token: str,
    identities: list[str],
) -> tuple[dict[str, Any], str, str]:
    """Verify every identity via ``shared_thread_link`` and return ``(thread, caller_uid, replay_token)``."""
    first_thread = None
    first_is_member = False
    for idx, uid in enumerate(identities):
        try:
            thread, is_member = await public_app.shared_thread_link(share_token, uid)
        except HTTPException:
            raise ShareLinkReadError() from None
        if idx == 0:
            first_thread = thread
            first_is_member = is_member
    assert first_thread is not None
    caller_uid = identities[0]
    replay_token = share_token
    if first_is_member:
        grant = await member_grants.mint_thread_grant(share_token, caller_uid)
        replay_token = grant.token
    return first_thread, caller_uid, replay_token


async def _read_thread_shared_file(
    share_token: str,
    rel_path: str,
    identities: list[str],
    *,
    offset_chars: int,
    max_chars: int,
) -> dict[str, Any]:
    """Read one file referenced by ``/s/<code>?path=<rel>`` under share-page ACL and redaction."""
    if not rel_path or rel_path.startswith("/") or _has_traversal(rel_path):
        raise ShareLinkReadError()
    _first_thread, caller_uid, replay_token = await _verify_thread_access(
        share_token, identities
    )
    try:
        target = await share_access.resolve_shared_files(
            replay_token,
            require_files=True,
            viewer_id=caller_uid,
            require_session=True,
        )
    except HTTPException:
        raise ShareLinkReadError() from None

    normalized_path = contained_relative_path(
        rel_path, target.work_dir, previous_dir_names_of(target.workspace)
    )
    if normalized_path is None or not target.visible(normalized_path):
        raise ShareLinkReadError()

    vault_secrets, resolved = await asyncio.gather(
        get_vault_secrets_for_redaction(target.workspace["user_id"]),
        share_files_app._shared_file_bytes(target, normalized_path),
    )
    if resolved is None:
        raise ShareLinkReadError()

    file_url = dalton_url(
        f"/s/{quote(share_token, safe='')}?path={quote(resolved.path, safe='/')}"
    )
    kind = comment_agent.classify_entry_file(resolved.path, resolved.mime)
    cap = _max_bytes_for_file(kind)
    if cap and len(resolved.content) > cap:
        mime_type = declared_type(resolved.mime, resolved.path)
        body_text = _too_large_note(resolved.path, mime_type, file_url)
        file_kind = kind or "binary"
    else:
        content = resolved.content
        should_redact = is_text_content_type(resolved.mime) or await asyncio.to_thread(
            is_utf8, content
        )
        if should_redact:
            content = await asyncio.to_thread(
                get_redactor().redact_bytes, content, vault_secrets=vault_secrets
            )
        body_text, file_kind = await convert_bytes_to_text(
            file_path=resolved.path,
            content_type=resolved.mime,
            raw=content,
            share_url=file_url,
        )
    return _build_sliced_result(
        share_kind="file",
        title=Path(resolved.path).name or resolved.path,
        url=file_url,
        body_text=body_text,
        offset_chars=offset_chars,
        max_chars=max_chars,
        path=resolved.path,
        file_kind=file_kind,
        allow_files=True,
    )


async def _read_thread_link(
    share_token: str,
    identities: list[str],
    *,
    offset_chars: int,
    max_chars: int,
) -> dict[str, Any]:
    first_thread, caller_uid, replay_token = await _verify_thread_access(
        share_token, identities
    )

    pages: list[list[str]] = []
    before_turn: int | None = None
    prev_cursor: int | None = None
    while True:
        try:
            if before_turn is None:
                replay_resp = await build_public_replay_response(
                    replay_token, viewer_id=caller_uid
                )
            else:
                replay_resp = await build_public_replay_response(
                    replay_token, before_turn=before_turn, viewer_id=caller_uid
                )
        except HTTPException:
            raise ShareLinkReadError() from None
        page_turns, history_page = await _collect_replay_page(replay_resp)
        pages.append(page_turns)
        if not history_page or not history_page.get("has_more"):
            break
        cursor = history_page.get("first_turn_index")
        if not isinstance(cursor, int) or isinstance(cursor, bool):
            break
        if prev_cursor is not None and cursor >= prev_cursor:
            break
        prev_cursor = cursor
        before_turn = cursor

    ordered_turns = [turn for page in reversed(pages) for turn in page]
    qa_text = "\n\n---\n\n".join(ordered_turns)

    meta = await prepare_public_thread_metadata(first_thread, None)
    allow_files = bool(meta.get("allow_files", False))
    if allow_files:
        try:
            target = await share_access.resolve_shared_files(
                replay_token,
                require_files=True,
                viewer_id=caller_uid,
                require_session=True,
            )
        except HTTPException:
            target = None
        if target is not None and target.allowed_paths is not None:
            visible_paths = [
                rel for rel in sorted(target.allowed_paths) if target.visible(rel)
            ]
            if visible_paths:
                listing = "分享中包含的文件：\n" + "\n".join(
                    f"- /s/{quote(share_token, safe='')}?path={quote(rel, safe='/')}"
                    for rel in visible_paths
                )
                qa_text = f"{qa_text}\n\n---\n\n{listing}" if qa_text else listing

    return _build_sliced_result(
        share_kind="thread",
        title=str(meta.get("title") or "Shared conversation"),
        url=dalton_url(f"/s/{quote(share_token, safe='')}"),
        body_text=qa_text,
        offset_chars=offset_chars,
        max_chars=max_chars,
        allow_files=allow_files,
    )


async def read_share_link(
    raw_link: str,
    *,
    identities: Sequence[str],
    offset_chars: int = 0,
    max_chars: int = DEFAULT_SLICE_CHARS,
    comments_offset_chars: int = 0,
    comments_max_chars: int = DEFAULT_COMMENTS_SLICE_CHARS,
    include_comments: bool = True,
    allowed_origins: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Read a same-site share link for *identities* (every identity must have access).

    Always returns the share-page view (published file version + comments only
    when commentable; redacted thread replay even for the thread's own owner).
    Raises ``ShareLinkReadError`` with a uniform message for any missing link,
    external site, or denied viewer.
    """
    uids = _dedup_identities(identities)
    if not uids:
        raise ShareLinkReadError()
    parsed = parse_share_link(raw_link, allowed_origins=allowed_origins)
    if parsed is None:
        raise ShareLinkReadError()
    hint, token, file_path = parsed

    if hint == "monitor":
        return await _read_monitor_slug(
            token,
            uids,
            offset_chars=offset_chars,
            max_chars=max_chars,
            comments_offset_chars=comments_offset_chars,
            comments_max_chars=comments_max_chars,
            include_comments=include_comments,
        )

    if hint == "code":
        file_result = await _read_file_link(
            token,
            uids,
            offset_chars=offset_chars,
            max_chars=max_chars,
            comments_offset_chars=comments_offset_chars,
            comments_max_chars=comments_max_chars,
            include_comments=include_comments,
        )
        if file_result is not None:
            return file_result
        return await _read_thread_link(
            token,
            uids,
            offset_chars=offset_chars,
            max_chars=max_chars,
        )

    if file_path is not None:
        return await _read_thread_shared_file(
            token,
            file_path,
            uids,
            offset_chars=offset_chars,
            max_chars=max_chars,
        )
    return await _read_thread_link(
        token,
        uids,
        offset_chars=offset_chars,
        max_chars=max_chars,
    )


def wrap_share_link_payload(data: dict[str, Any], raw_link: str) -> dict[str, Any]:
    """Wrap share-link content (and comments, if present) as untrusted external content."""
    from src.dalton.tools.colleague_workspace_tools import (
        wrap_external_untrusted_content,
    )

    src_label = str(data.get("url") or raw_link)
    payload: dict[str, Any] = {"success": True, **data}
    raw_body = str(payload.get("content") or "")
    payload["content"] = (
        wrap_external_untrusted_content(src_label, raw_body) if raw_body else ""
    )
    if "comments" in payload:
        raw_comments = str(payload.get("comments") or "")
        payload["comments"] = (
            wrap_external_untrusted_content(f"{src_label}#comments", raw_comments)
            if raw_comments
            else ""
        )
    return payload


async def try_read_share_link_command(
    thread_id: str,
    *,
    user_id: str,
    offset_chars: int = 0,
    max_chars: int = DEFAULT_SLICE_CHARS,
    comments_offset_chars: int = 0,
    tool_call_id: str = "",
) -> Any | None:
    """If *thread_id* is a same-site share link, return a tool ``Command``; else ``None``.

    External or protocol-relative URLs shaped like share links are refused with
    the uniform ``SHARE_LINK_NOT_FOUND_MESSAGE`` instead of falling through.
    """
    from src.tools.secretary._commands import error_command, success_command

    if not is_share_link(thread_id):
        if is_foreign_share_url(thread_id):
            return error_command(SHARE_LINK_NOT_FOUND_MESSAGE, tool_call_id)
        return None
    try:
        data = await read_share_link(
            thread_id,
            identities=[user_id],
            offset_chars=offset_chars,
            max_chars=max_chars,
            comments_offset_chars=comments_offset_chars,
        )
    except ShareLinkReadError as exc:
        return error_command(exc.message, tool_call_id)
    return success_command(wrap_share_link_payload(data, thread_id), tool_call_id)
