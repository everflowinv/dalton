"""Internal card inline-image reader for active ``in_flight`` channel deliveries.

Serves verified image bytes for ``GET /api/v1/dalton/channels/internal/card-media``
using only the active ``(delivery_key, delivery_attempt)`` claim and DB-authoritative
workspace / thread bindings across the three card chains:

- Chain A (``kind == 'data_task'``): scheduled reports (``automation_report``) and
  chat card pushes (``card_push``).
- Chain B (``kind == 'automation_notify'``): automation completion summaries
  (``automation_completion``).
- Chain C (``kind in ('agent_send', 'fallback')``): conversation replies, replay,
  and ``:imgfix``.

All URL queries, fragments, and download/share/media tickets are stripped and never
validated or proxied. Only ``.png``, ``.jpg``, ``.jpeg``, ``.gif``, and ``.webp``
files up to 10 MiB with matching binary magic bytes are served.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
import html
import logging
import os
import posixpath
import re
from typing import Any, Literal
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID

from fastapi import HTTPException
from psycopg.rows import dict_row

from src.dalton.capabilities import require_channel_platform_capability
from src.dalton.channel_deliverables import (
    get_live_sandbox,
    guess_deliverable_mime_type,
    has_control_chars,
    normalize_deliverable_rel_path,
    read_offline_backup,
    validate_deliverable_magic_bytes,
    verify_offline_deliverable_version,
    verify_online_deliverable_version,
)
from src.dalton.channels.outbound_gate import outbound_refusal
from src.dalton.colleague_outbound_guard import is_run_row_outbound_blocked
from src.dalton.database.automation_notifications import (
    automation_notify_delivery_key,
    payload_mapping,
)
from src.dalton.database.automation_reports import REPORT_SOURCE
from src.dalton.database.channel_gateway import _delivery_attempt
from src.dalton.database.weixin_multi_account import (
    StaleGatewayEpochError,
    verify_gateway_epoch_in_tx,
)
from src.dalton.services.card_push import CARD_PUSH_SOURCE
from src.dalton.share_media import (
    candidate_upstream_keys,
    read_controlled_object_bytes,
    strip_private_media_prefix,
    to_private_media_key,
)
from src.dalton.storage_refs import extract_response_image_object_key
from src.server.database.home_workspace import get_home_workspace_id
from src.server.database.pool import get_db_connection
from src.server.services.workspace_file_containment import (
    FileTooLargeToServe,
    contained_absolute_path,
    is_within,
    read_contained_sandbox_file_versioned,
)

logger = logging.getLogger(__name__)

CARD_MEDIA_MAX_BYTES = 10 * 1024 * 1024  # 10 MiB (matches Feishu image upload limit)
CARD_MEDIA_ALLOWED_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp"}
)

_PRIVATE_RESPONSE_IMAGES_PREFIX = "private-media/response-images/"
_HTML_IMG_TAG_RE = re.compile(r"""<img\b(?:[^>"']|"[^"]*"|'[^']*')*>""", re.IGNORECASE)
_HTML_SRC_ATTR_RE = re.compile(
    r"""(?<![A-Za-z0-9_-])src\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""",
    re.IGNORECASE,
)
_REF_DEF_LINE_RE = re.compile(
    r"""^[ ]{0,3}\[([^\]]+)\]:[ \t]*(?:<([^>\n]+)>|([^\s]+))""",
)
_FENCE_LINE_RE = re.compile(r"""^[ ]{0,3}(`{3,}|~{3,})""")


@dataclass(frozen=True)
class ParsedCardMediaPath:
    """Normalized pure card-media path with query strings, fragments, and tickets removed."""

    kind: Literal["workspace_file", "response_image"]
    filename: str
    ext: str
    rel_path: str | None = None
    object_key: str | None = None
    thread_id: str | None = None


def _normalize_uuid(raw: Any) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return str(UUID(text))
    except ValueError:
        return None


def _controlled_object_size(key: str) -> int | None:
    """Query object size via storage HEAD before downloading, when supported."""
    from src.utils.storage import object_size

    for candidate in candidate_upstream_keys(key):
        size = object_size(candidate)
        if size is not None:
            return size
    return None


def _parse_gateway_epoch(raw: int | str | None) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise StaleGatewayEpochError("Invalid X-Gateway-Epoch header")
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = int(text)
    except ValueError as exc:
        raise StaleGatewayEpochError("Invalid X-Gateway-Epoch header") from exc
    if val <= 0:
        raise StaleGatewayEpochError("Invalid X-Gateway-Epoch header")
    return val


def _parse_response_image_key(raw: str) -> ParsedCardMediaPath | None:
    obj_key = extract_response_image_object_key(raw)
    if not obj_key:
        return None
    canonical_key = to_private_media_key(obj_key)
    if not canonical_key.startswith(_PRIVATE_RESPONSE_IMAGES_PREFIX):
        return None
    tail = canonical_key[len(_PRIVATE_RESPONSE_IMAGES_PREFIX) :]
    parts = tail.split("/")
    if len(parts) != 3 or any(not p or p in (".", "..") for p in parts):
        return None
    thread_id, _sha_hex, basename = parts
    _, ext = os.path.splitext(basename)
    ext_lower = ext.lower()
    if ext_lower not in CARD_MEDIA_ALLOWED_EXTENSIONS:
        return None
    return ParsedCardMediaPath(
        kind="response_image",
        filename=basename,
        ext=ext_lower,
        object_key=canonical_key,
        thread_id=thread_id,
    )


def parse_card_media_path(raw_path: str | None) -> ParsedCardMediaPath | None:
    """Parse a pure workspace image path or ``private-media/response-images/...`` key.

    Strips query strings and fragments before validation. Rejects URL schemes,
    leading slashes (including ``/api/v1/...`` download/share/media ticket paths),
    traversal, hidden/excluded segments, and extensions outside
    ``{.png, .jpg, .jpeg, .gif, .webp}``.
    """
    if not isinstance(raw_path, str):
        return None
    if has_control_chars(raw_path):
        return None
    base = raw_path.strip().split("#", 1)[0].split("?", 1)[0].strip()
    if not base or has_control_chars(base):
        return None
    try:
        split = urlsplit(base)
    except ValueError:
        return None
    if "://" in base or split.scheme:
        return None
    base = base.replace("\\", "/")
    if base.startswith("/"):
        return None

    if base.startswith("private-media/") or base.startswith("response-images/"):
        if not base.startswith(_PRIVATE_RESPONSE_IMAGES_PREFIX):
            return None
        return _parse_response_image_key(base)

    rel = normalize_deliverable_rel_path(base)
    if rel is None:
        return None
    filename = posixpath.basename(rel)
    _, ext = os.path.splitext(filename)
    ext_lower = ext.lower()
    if ext_lower not in CARD_MEDIA_ALLOWED_EXTENSIONS:
        return None
    return ParsedCardMediaPath(
        kind="workspace_file",
        filename=filename,
        ext=ext_lower,
        rel_path=rel,
    )


def _strip_fenced_code_lines(markdown: str) -> str:
    """Replace fenced code blocks with blank lines so code examples are not parsed as images."""
    out: list[str] = []
    in_fence_char: str | None = None
    in_fence_len = 0
    for line in markdown.splitlines():
        m = _FENCE_LINE_RE.match(line)
        if m:
            marker = m.group(1)
            ch = marker[0]
            if in_fence_char is None:
                in_fence_char = ch
                in_fence_len = len(marker)
                out.append("")
                continue
            if ch == in_fence_char and len(marker) >= in_fence_len and not line[m.end() :].strip():
                in_fence_char = None
                in_fence_len = 0
                out.append("")
                continue
        out.append("" if in_fence_char is not None else line)
    return "\n".join(out)


def _mask_inline_code_spans(text: str) -> str:
    """Mask backtick inline code spans with spaces while preserving line structure."""
    chars = list(text)
    n = len(chars)
    i = 0
    while i < n:
        if chars[i] == "`":
            tick_start = i
            while i < n and chars[i] == "`":
                i += 1
            tick_len = i - tick_start
            j = i
            found = -1
            while j < n:
                if chars[j] == "`":
                    close_start = j
                    while j < n and chars[j] == "`":
                        j += 1
                    if j - close_start == tick_len:
                        found = j
                        break
                else:
                    j += 1
            if found != -1:
                for k in range(tick_start, found):
                    if chars[k] != "\n":
                        chars[k] = " "
                i = found
            continue
        i += 1
    return "".join(chars)


def _normalize_ref_label(label: str) -> str:
    return " ".join(label.strip().lower().split())


def _extract_markdown_dest_from_parens(text: str, open_paren_idx: int) -> tuple[str | None, int]:
    """Parse ``(dest [title])`` starting at ``open_paren_idx`` with balanced parentheses."""
    n = len(text)
    i = open_paren_idx + 1
    while i < n and text[i] in " \t\r\n":
        i += 1
    if i >= n:
        return None, open_paren_idx + 1

    if text[i] == "<":
        i += 1
        start = i
        while i < n and text[i] not in ">\n":
            if text[i] == "\\" and i + 1 < n:
                i += 2
                continue
            i += 1
        if i >= n or text[i] != ">":
            return None, open_paren_idx + 1
        dest = text[start:i].strip()
        i += 1
        while i < n and text[i] != ")":
            if text[i] == "\\" and i + 1 < n:
                i += 2
                continue
            if text[i] in ('"', "'"):
                quote = text[i]
                i += 1
                while i < n and text[i] != quote:
                    if text[i] == "\\" and i + 1 < n:
                        i += 2
                        continue
                    i += 1
                if i < n:
                    i += 1
                continue
            i += 1
        if i >= n or text[i] != ")":
            return None, open_paren_idx + 1
        return dest, i + 1

    start = i
    depth = 0
    dest_end: int | None = None
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                if dest_end is None:
                    dest_end = i
                return text[start:dest_end].strip(), i + 1
            depth -= 1
        elif ch in " \t\r\n" and depth == 0 and dest_end is None:
            dest_end = i
        elif ch in ('"', "'") and depth == 0 and dest_end is not None:
            quote = ch
            i += 1
            while i < n and text[i] != quote:
                if text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                i += 1
        i += 1
    return None, open_paren_idx + 1


def _extract_markdown_image_destinations(markdown: str) -> list[str]:
    """Extract raw image destinations from inline, reference, and HTML ``<img>`` syntax."""
    no_fences = _strip_fenced_code_lines(markdown)
    ref_defs: dict[str, str] = {}
    for line in no_fences.splitlines():
        m = _REF_DEF_LINE_RE.match(line)
        if m:
            label = _normalize_ref_label(m.group(1))
            dest = (m.group(2) or m.group(3) or "").strip()
            if label and dest and label not in ref_defs:
                ref_defs[label] = dest

    masked = _mask_inline_code_spans(no_fences)
    destinations: list[str] = []

    n = len(masked)
    i = 0
    while i < n:
        if masked[i] == "\\" and i + 1 < n:
            i += 2
            continue
        if masked[i] == "!" and i + 1 < n and masked[i + 1] == "[":
            alt_start = i + 2
            j = alt_start
            bracket_depth = 1
            while j < n and bracket_depth > 0:
                if masked[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if masked[j] == "[":
                    bracket_depth += 1
                elif masked[j] == "]":
                    bracket_depth -= 1
                j += 1
            if bracket_depth != 0:
                i += 2
                continue
            alt_text = masked[alt_start : j - 1]
            if j < n and masked[j] == "(":
                dest, next_idx = _extract_markdown_dest_from_parens(masked, j)
                if dest:
                    destinations.append(dest)
                i = next_idx
                continue
            if j < n and masked[j] == "[":
                ref_start = j + 1
                k = ref_start
                while k < n and masked[k] not in "]\n":
                    if masked[k] == "\\" and k + 1 < n:
                        k += 2
                        continue
                    k += 1
                if k < n and masked[k] == "]":
                    raw_ref = masked[ref_start:k]
                    key = _normalize_ref_label(raw_ref or alt_text)
                    resolved = ref_defs.get(key)
                    if resolved:
                        destinations.append(resolved)
                    i = k + 1
                    continue
            # Shortcut reference image: ![label]
            shortcut_key = _normalize_ref_label(alt_text)
            if shortcut_key and shortcut_key in ref_defs:
                destinations.append(ref_defs[shortcut_key])
            i = j
            continue
        i += 1

    for tag_match in _HTML_IMG_TAG_RE.finditer(masked):
        src_match = _HTML_SRC_ATTR_RE.search(tag_match.group(0))
        if not src_match:
            continue
        raw_src = src_match.group(1) or src_match.group(2) or src_match.group(3) or ""
        cleaned_src = html.unescape(raw_src).strip()
        if cleaned_src:
            destinations.append(cleaned_src)

    return destinations


def _resolve_card_image_destination(
    dest: str,
    *,
    bound_workspace_id: str | None = None,
    bound_thread_id: str | None = None,
) -> ParsedCardMediaPath | None:
    """Resolve one image destination found in a persisted card into a canonical path."""
    cleaned = str(dest or "").strip()
    if cleaned.startswith("<") and cleaned.endswith(">"):
        cleaned = cleaned[1:-1].strip()
    if not cleaned or has_control_chars(cleaned):
        return None

    # 1. Direct relative path or private-media/response-images/... key
    direct = parse_card_media_path(cleaned)
    if direct is not None:
        return direct

    # 2. Main-bucket response-image URL (if any legacy/full URL form is stored)
    resp_parsed = _parse_response_image_key(cleaned)
    if resp_parsed is not None:
        return resp_parsed

    # 3. Web deep link emitted by rewrite_workspace_links_for_external:
    #    https://<webBase>/chat/t/<handle|tid>?file=<encoded_path>
    #    https://<webBase>/chat/<workspace_id>?file=<encoded_path>
    try:
        split = urlsplit(cleaned)
    except ValueError:
        return None
    if split.scheme and split.scheme.lower() not in ("http", "https"):
        return None
    path_parts = [p for p in (split.path or "").split("/") if p]
    file_vals = parse_qs(split.query or "").get("file")
    if not file_vals or not file_vals[0]:
        return None

    if len(path_parts) == 3 and path_parts[0] == "chat" and path_parts[1] == "t":
        tid_seg = unquote(path_parts[2]).strip()
        tid_uuid = _normalize_uuid(tid_seg)
        if tid_uuid is None or not bound_thread_id or tid_uuid.lower() != bound_thread_id.lower():
            return None
    elif len(path_parts) == 2 and path_parts[0] == "chat" and path_parts[1] != "t":
        ws_seg = unquote(path_parts[1]).strip()
        if bound_workspace_id and ws_seg.lower() != bound_workspace_id.lower():
            return None
    else:
        return None

    candidate_rel = unquote(file_vals[0]).strip()
    parsed_rel = parse_card_media_path(candidate_rel)
    if parsed_rel is not None and parsed_rel.kind == "workspace_file":
        return parsed_rel
    return None


def extract_card_image_refs(
    card: Any,
    *,
    bound_workspace_id: str | None = None,
    bound_thread_id: str | None = None,
) -> tuple[set[str], set[str]]:
    """Return ``(workspace_rel_paths, response_image_object_keys)`` referenced in ``card``."""
    ws_paths: set[str] = set()
    resp_keys: set[str] = set()

    def _walk(node: Any) -> None:
        if isinstance(node, Mapping):
            if str(node.get("tag") or "").strip() == "markdown" and isinstance(
                node.get("content"), str
            ):
                for dest in _extract_markdown_image_destinations(node["content"]):
                    resolved = _resolve_card_image_destination(
                        dest,
                        bound_workspace_id=bound_workspace_id,
                        bound_thread_id=bound_thread_id,
                    )
                    if resolved is None:
                        continue
                    if resolved.kind == "workspace_file" and resolved.rel_path:
                        ws_paths.add(resolved.rel_path)
                    elif resolved.kind == "response_image" and resolved.object_key:
                        resp_keys.add(resolved.object_key)
            for value in node.values():
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(card)
    return ws_paths, resp_keys


def _extract_replay_facts_response_image_keys(
    facts_containers: Iterable[Any],
    *,
    thread_id: str,
) -> set[str]:
    """Collect canonical ``private-media/response-images/{thread_id}/...`` keys from replay_facts."""
    expected_prefix = f"response-images/{thread_id}/"
    keys: set[str] = set()
    for container in facts_containers:
        if not isinstance(container, Mapping):
            continue
        facts = container.get("replay_facts") if "replay_facts" in container else container
        if not isinstance(facts, Mapping):
            continue
        raw_urls: list[Any] = []
        imgs = facts.get("images")
        if isinstance(imgs, Mapping):
            raw_urls.extend(imgs.values())
        elif isinstance(imgs, list):
            raw_urls.extend(imgs)
        imgs_by_msg = facts.get("images_by_message")
        if isinstance(imgs_by_msg, Mapping):
            for per_msg in imgs_by_msg.values():
                if isinstance(per_msg, Mapping):
                    raw_urls.extend(per_msg.values())
                elif isinstance(per_msg, list):
                    raw_urls.extend(per_msg)
        for u in raw_urls:
            if not isinstance(u, str) or not u.strip():
                continue
            clean_u = u.strip()
            obj_key = extract_response_image_object_key(clean_u)
            if not obj_key:
                stripped = clean_u.split("#", 1)[0].split("?", 1)[0].strip()
                if stripped.startswith(("private-media/response-images/", "response-images/")):
                    obj_key = stripped
            if not obj_key:
                continue
            stripped_key = strip_private_media_prefix(obj_key)
            if stripped_key.startswith(expected_prefix):
                keys.add(to_private_media_key(stripped_key))
    return keys


def _parse_data_task_item_index(delivery_key: str) -> int | None:
    if not delivery_key.startswith("data_task:") or ":failure_alert:item:" in delivery_key:
        return None
    prefix, sep, tail = delivery_key.rpartition(":item:")
    if not sep or not prefix or not tail.isdigit():
        return None
    return int(tail)


async def _load_thread_replay_facts_image_keys(
    cur: Any,
    thread_id: str,
) -> set[str]:
    norm_tid = _normalize_uuid(thread_id)
    if norm_tid is None:
        return set()
    await cur.execute(
        """
        SELECT replay_facts
        FROM conversation_responses
        WHERE conversation_thread_id = %s::uuid
          AND replay_facts IS NOT NULL
        """,
        (norm_tid,),
    )
    rows = await cur.fetchall()
    return _extract_replay_facts_response_image_keys(rows or (), thread_id=norm_tid)


async def _enforce_outbound_refusal(thread_id: str | None) -> None:
    if not thread_id:
        return
    refusal = await outbound_refusal(None, thread_id)
    if refusal is not None:
        code, message = refusal
        raise HTTPException(
            status_code=403,
            detail={"code": code, "message": message},
        )


def _find_turn_deliverable_entry(
    run_row: Mapping[str, Any],
    *,
    workspace_id: str,
    rel_path: str,
) -> dict[str, Any] | None:
    run_meta = run_row.get("metadata")
    if not isinstance(run_meta, Mapping):
        return None
    raw_deliverables = run_meta.get("turn_deliverables")
    if not isinstance(raw_deliverables, list):
        return None
    for item in raw_deliverables:
        if not isinstance(item, Mapping):
            continue
        item_ws = str(item.get("workspace_id") or "").strip()
        item_path = normalize_deliverable_rel_path(item.get("path"))
        if item_ws.lower() == workspace_id.lower() and item_path == rel_path:
            if item.get("stamp") is not None or str(item.get("sha256") or "").strip():
                return dict(item)
    return None


async def _read_workspace_image_bytes(
    *,
    workspace_id: str,
    rel_path: str,
    user_id: str,
    recorded_entry: dict[str, Any] | None,
    conn: Any,
    get_live_sandbox_fn: Callable[[str], Awaitable[tuple[Any | None, str | None]]] | None,
    versioned_reader_fn: Callable[..., Awaitable[Any]],
    offline_backup_reader_fn: Callable[..., Awaitable[dict[str, Any] | None]] | None,
) -> bytes:
    expected_sha256: str | None = None
    expected_size: int | None = None
    recorded_stamp: dict[str, Any] | None = None
    if recorded_entry is not None:
        raw_sha = str(recorded_entry.get("sha256") or "").strip().lower()
        expected_sha256 = raw_sha or None
        raw_size = recorded_entry.get("size")
        if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size > 0:
            expected_size = raw_size
            if expected_size > CARD_MEDIA_MAX_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail={
                        "code": "card_media_too_large",
                        "message": "Card media file exceeds 10 MiB limit.",
                    },
                )
        raw_stamp = recorded_entry.get("stamp")
        if isinstance(raw_stamp, dict):
            recorded_stamp = raw_stamp

    if get_live_sandbox_fn is not None:
        sandbox, work_dir = await get_live_sandbox_fn(workspace_id)
    else:
        sandbox, work_dir = await get_live_sandbox(workspace_id, user_id=user_id)

    if sandbox is not None and work_dir:
        abs_path = contained_absolute_path(rel_path, work_dir)
        if abs_path is None:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "card_media_path_not_allowed",
                    "message": "Path escapes workspace containment.",
                },
            )
        try:
            contained = await versioned_reader_fn(
                sandbox, abs_path, work_dir=work_dir
            )
        except FileTooLargeToServe as exc:
            raise HTTPException(
                status_code=413,
                detail={
                    "code": "card_media_too_large",
                    "message": "Card media file exceeds 10 MiB limit.",
                },
            ) from exc

        if contained is None or contained.content is None:
            if recorded_entry is not None:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "deliverable_version_mismatch",
                        "message": "File missing or modified during read.",
                    },
                )
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "card_media_not_found",
                    "message": "Card media file not found.",
                },
            )

        wd = work_dir.strip().rstrip("/")
        if not is_within(wd, contained.canonical):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "card_media_path_not_allowed",
                    "message": "Resolved path escapes workspace containment.",
                },
            )
        # Exact comparison: normalization strips whitespace, so a symlink to a
        # sibling whose name differs only by trailing spaces must not pass.
        canon_rel = rel_path
        if contained.canonical != f"{wd}/{rel_path}":
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "card_media_path_not_allowed",
                    "message": "Resolved path does not match requested path.",
                },
            )
        _, canon_ext = os.path.splitext(posixpath.basename(canon_rel))
        if canon_ext.lower() not in CARD_MEDIA_ALLOWED_EXTENSIONS:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "card_media_path_not_allowed",
                    "message": "Resolved image extension is not allowed.",
                },
            )

        raw_bytes = contained.content
        if len(raw_bytes) > CARD_MEDIA_MAX_BYTES:
            raise HTTPException(
                status_code=413,
                detail={
                    "code": "card_media_too_large",
                    "message": "Card media file exceeds 10 MiB limit.",
                },
            )
        if recorded_entry is not None:
            verify_online_deliverable_version(
                content=raw_bytes,
                stamp=contained.stamp,
                expected_size=expected_size,
                expected_sha256=expected_sha256,
                recorded_stamp=recorded_stamp,
            )
        return raw_bytes

    offline_reader = offline_backup_reader_fn or read_offline_backup
    try:
        backup = await offline_reader(
            workspace_id,
            rel_path,
            user_id=user_id,
            conn=conn,
            max_bytes=CARD_MEDIA_MAX_BYTES,
        )
    except FileTooLargeToServe as exc:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "card_media_too_large",
                "message": "Card media file exceeds 10 MiB limit.",
            },
        ) from exc
    if not backup or not isinstance(backup.get("content"), (bytes, bytearray)):
        if recorded_entry is not None:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "deliverable_version_mismatch",
                    "message": "Offline backup missing for recorded file.",
                },
            )
        raise HTTPException(
            status_code=404,
            detail={
                "code": "card_media_not_found",
                "message": "Card media file not found in offline backup.",
            },
        )
    raw_bytes = bytes(backup["content"])
    b_size = int(backup.get("file_size") or len(raw_bytes))
    if len(raw_bytes) > CARD_MEDIA_MAX_BYTES or b_size > CARD_MEDIA_MAX_BYTES:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "card_media_too_large",
                "message": "Card media file exceeds 10 MiB limit.",
            },
        )
    if recorded_entry is not None:
        verify_offline_deliverable_version(
            backup=backup,
            raw_bytes=raw_bytes,
            expected_size=expected_size,
            expected_sha256=expected_sha256,
            recorded_stamp=recorded_stamp,
        )
    return raw_bytes


async def download_card_media(
    *,
    delivery_key: str,
    delivery_attempt: int,
    path: str,
    gateway_epoch: int | str | None = None,
    conn: Any = None,
    get_live_sandbox_fn: Callable[[str], Awaitable[tuple[Any | None, str | None]]] | None = None,
    versioned_reader_fn: Callable[..., Awaitable[Any]] = read_contained_sandbox_file_versioned,
    offline_backup_reader_fn: Callable[..., Awaitable[dict[str, Any] | None]] | None = None,
    read_private_media_fn: Callable[[str], bytes | None] | None = None,
    private_media_size_fn: Callable[[str], int | None] | None = None,
) -> tuple[bytes, str, str]:
    """Verify an active ``in_flight`` delivery claim and return verified card image bytes.

    Returns ``(image_bytes, mime_type, filename)``.
    """
    cleaned_key = str(delivery_key or "").strip()
    if (
        not cleaned_key
        or isinstance(delivery_attempt, bool)
        or not isinstance(delivery_attempt, int)
        or delivery_attempt < 1
    ):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_card_media_request",
                "message": "delivery_key and positive integer delivery_attempt are required.",
            },
        )

    parsed = parse_card_media_path(path)
    if parsed is None:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "card_media_path_not_allowed",
                "message": "Card media path or image extension is not allowed.",
            },
        )

    if cleaned_key.startswith("deliverables-links:"):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "card_media_kind_not_allowed",
                "message": "Card media download is not allowed for link-only deliveries.",
            },
        )

    bound_workspace_id: str | None = None
    bound_thread_id: str | None = None
    user_id = ""
    recorded_entry: dict[str, Any] | None = None

    async with get_db_connection(conn) as owned_conn:
        async with owned_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT delivery_key, kind, user_id, thread_id::text AS thread_id,
                       run_id, execution_id::text AS execution_id,
                       platform, target_address, status, delivery_attempt
                FROM dalton_channel_deliveries
                WHERE delivery_key = %s
                """,
                (cleaned_key,),
            )
            d_row = await cur.fetchone()
            if not d_row:
                raise HTTPException(
                    status_code=404,
                    detail={
                        "code": "delivery_not_found",
                        "message": "Delivery not found.",
                    },
                )
            d_row = dict(d_row)
            platform = str(d_row.get("platform") or "").strip().lower()
            # Platform sub-capability check BEFORE epoch parsing (R7 Decision #8).
            require_channel_platform_capability(platform)

            parsed_epoch = _parse_gateway_epoch(gateway_epoch)
            await verify_gateway_epoch_in_tx(
                cur,
                parsed_epoch,
                required=False,
                platform=platform,
                enforce_post_lease_for_non_weixin=False,
            )

            if str(d_row.get("status") or "").strip().lower() != "in_flight":
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "delivery_not_in_flight",
                        "message": "Delivery is not in_flight.",
                    },
                )
            current_attempt = _delivery_attempt(d_row)
            if current_attempt <= 0 or int(delivery_attempt) != current_attempt:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "delivery_attempt_mismatch",
                        "message": (
                            f"delivery_attempt mismatch: requested {delivery_attempt}, "
                            f"current {current_attempt}."
                        ),
                    },
                )

            kind = str(d_row.get("kind") or "").strip().lower()
            user_id = str(d_row.get("user_id") or "").strip()

            # Chain A: scheduled reports (automation_report) and chat card pushes (card_push).
            if kind == "data_task":
                item_index = _parse_data_task_item_index(cleaned_key)
                if item_index is None:
                    raise HTTPException(
                        status_code=403,
                        detail={
                            "code": "card_media_key_not_allowed",
                            "message": "delivery_key does not address a card item.",
                        },
                    )
                claim_exec_id = str(
                    d_row.get("execution_id") or d_row.get("run_id") or ""
                ).strip()
                if not claim_exec_id:
                    raise HTTPException(
                        status_code=404,
                        detail={
                            "code": "delivery_not_found",
                            "message": "Claim row is missing execution_id.",
                        },
                    )
                await cur.execute(
                    """
                    SELECT delivery_id::text AS delivery_id,
                           execution_id,
                           automation_id,
                           user_id,
                           channel,
                           target,
                           payload_json
                    FROM dalton_notify_deliveries
                    WHERE lower(execution_id) = lower(%s)
                    """,
                    (claim_exec_id,),
                )
                outer_rows = await cur.fetchall() or []
                matched_outer: dict[str, Any] | None = None
                matched_payload: dict[str, Any] = {}
                for row in outer_rows:
                    if not isinstance(row, Mapping):
                        continue
                    p = payload_mapping(row.get("payload_json"))
                    rkeys = p.get("reconcile_delivery_keys")
                    if isinstance(rkeys, list) and cleaned_key in [
                        str(k).strip() for k in rkeys
                    ]:
                        matched_outer = dict(row)
                        matched_payload = p
                        break
                if matched_outer is None:
                    raise HTTPException(
                        status_code=404,
                        detail={
                            "code": "delivery_not_found",
                            "message": "Matching outer notification delivery not found.",
                        },
                    )
                user_id = (
                    user_id
                    or str(matched_outer.get("user_id") or "").strip()
                    or str(matched_payload.get("owner_user_id") or "").strip()
                )
                source = str(matched_payload.get("source") or "").strip()

                if source == REPORT_SOURCE:
                    auto_id = _normalize_uuid(
                        matched_outer.get("automation_id")
                        or matched_payload.get("automation_id")
                    )
                    if auto_id is not None:
                        await cur.execute(
                            """
                            SELECT workspace_id::text AS workspace_id
                            FROM automations
                            WHERE automation_id = %s::uuid
                            """,
                            (auto_id,),
                        )
                        a_row = await cur.fetchone()
                        if a_row and a_row.get("workspace_id"):
                            bound_workspace_id = str(a_row["workspace_id"]).strip()
                    report_exec_id = _normalize_uuid(
                        matched_outer.get("execution_id")
                        or matched_payload.get("first_execution_id")
                    )
                    if report_exec_id is not None:
                        await cur.execute(
                            """
                            SELECT conversation_thread_id::text AS conversation_thread_id
                            FROM automation_executions
                            WHERE automation_execution_id = %s::uuid
                            """,
                            (report_exec_id,),
                        )
                        ae_row = await cur.fetchone()
                        if ae_row and ae_row.get("conversation_thread_id"):
                            bound_thread_id = _normalize_uuid(
                                ae_row["conversation_thread_id"]
                            )
                    await _enforce_outbound_refusal(bound_thread_id)

                elif source == CARD_PUSH_SOURCE:
                    bound_thread_id = _normalize_uuid(matched_payload.get("thread_id"))
                    if bound_thread_id is None:
                        raise HTTPException(
                            status_code=403,
                            detail={
                                "code": "card_media_thread_missing",
                                "message": "Card push is missing a valid thread_id.",
                            },
                        )
                    await _enforce_outbound_refusal(bound_thread_id)
                    origin_aid = _normalize_uuid(
                        matched_outer.get("automation_id")
                        or matched_payload.get("origin_automation_id")
                    )
                    if origin_aid is not None:
                        await cur.execute(
                            """
                            SELECT workspace_id::text AS workspace_id
                            FROM automations
                            WHERE automation_id = %s::uuid
                            """,
                            (origin_aid,),
                        )
                        a_row = await cur.fetchone()
                        if a_row and a_row.get("workspace_id"):
                            bound_workspace_id = str(a_row["workspace_id"]).strip()
                    else:
                        await cur.execute(
                            """
                            SELECT workspace_id::text AS workspace_id, user_id
                            FROM conversation_threads
                            WHERE conversation_thread_id = %s::uuid
                            """,
                            (bound_thread_id,),
                        )
                        th_row = await cur.fetchone()
                        if not th_row:
                            raise HTTPException(
                                status_code=403,
                                detail={
                                    "code": "card_media_thread_not_found",
                                    "message": "Card push thread not found.",
                                },
                            )
                        ws_val = str(th_row.get("workspace_id") or "").strip()
                        if ws_val:
                            bound_workspace_id = ws_val
                        else:
                            owner_uid = (
                                str(th_row.get("user_id") or "").strip()
                                or str(matched_payload.get("sender_user_id") or "").strip()
                                or user_id
                            )
                            if owner_uid:
                                bound_workspace_id = get_home_workspace_id(owner_uid)
                else:
                    raise HTTPException(
                        status_code=403,
                        detail={
                            "code": "card_media_source_not_allowed",
                            "message": "Delivery source is not eligible for card media.",
                        },
                    )

                cards = matched_payload.get("cards")
                if (
                    not isinstance(cards, list)
                    or item_index < 0
                    or item_index >= len(cards)
                    or not isinstance(cards[item_index], Mapping)
                ):
                    raise HTTPException(
                        status_code=404,
                        detail={
                            "code": "card_media_not_found",
                            "message": "Persisted card item not found.",
                        },
                    )
                card_ws_paths, card_resp_keys = extract_card_image_refs(
                    cards[item_index],
                    bound_workspace_id=bound_workspace_id,
                    bound_thread_id=bound_thread_id,
                )

                if parsed.kind == "workspace_file":
                    if not bound_workspace_id:
                        raise HTTPException(
                            status_code=403,
                            detail={
                                "code": "card_media_workspace_missing",
                                "message": "Bound workspace could not be resolved.",
                            },
                        )
                    if parsed.rel_path not in card_ws_paths:
                        raise HTTPException(
                            status_code=404,
                            detail={
                                "code": "card_media_not_referenced",
                                "message": "Image path is not referenced by this persisted card.",
                            },
                        )
                else:
                    if (
                        not bound_thread_id
                        or not parsed.thread_id
                        or parsed.thread_id.lower() != bound_thread_id.lower()
                    ):
                        raise HTTPException(
                            status_code=403,
                            detail={
                                "code": "card_media_thread_mismatch",
                                "message": "Response image does not belong to the bound thread.",
                            },
                        )
                    if parsed.object_key not in card_resp_keys:
                        raise HTTPException(
                            status_code=404,
                            detail={
                                "code": "card_media_not_referenced",
                                "message": "Response image is not referenced by this persisted card.",
                            },
                        )
                    replay_keys = await _load_thread_replay_facts_image_keys(
                        cur, bound_thread_id
                    )
                    if parsed.object_key not in replay_keys:
                        raise HTTPException(
                            status_code=404,
                            detail={
                                "code": "card_media_not_found",
                                "message": "Response image is not recorded in thread replay_facts.",
                            },
                        )

            # Chain B: automation completion summary (automation_completion).
            elif kind == "automation_notify":
                notify_delivery_id = _normalize_uuid(d_row.get("execution_id"))
                if (
                    notify_delivery_id is None
                    or cleaned_key != automation_notify_delivery_key(notify_delivery_id)
                ):
                    raise HTTPException(
                        status_code=403,
                        detail={
                            "code": "card_media_key_not_allowed",
                            "message": "delivery_key does not match automation notification execution_id.",
                        },
                    )
                await cur.execute(
                    """
                    SELECT d.delivery_id::text AS delivery_id,
                           d.execution_id,
                           d.automation_id,
                           d.user_id,
                           d.payload_json,
                           a.workspace_id::text AS workspace_id,
                           ae.conversation_thread_id::text AS conversation_thread_id
                    FROM dalton_notify_deliveries d
                    LEFT JOIN automations a
                      ON a.automation_id = CASE
                          WHEN d.automation_id ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
                          THEN d.automation_id::uuid
                          ELSE NULL
                      END
                    LEFT JOIN automation_executions ae
                      ON ae.automation_execution_id = CASE
                          WHEN d.execution_id ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
                          THEN d.execution_id::uuid
                          ELSE NULL
                      END
                    WHERE d.delivery_id = %s::uuid
                    """,
                    (notify_delivery_id,),
                )
                n_row = await cur.fetchone()
                if not n_row:
                    raise HTTPException(
                        status_code=404,
                        detail={
                            "code": "delivery_not_found",
                            "message": "Automation notification delivery not found.",
                        },
                    )
                n_row = dict(n_row)
                n_payload = payload_mapping(n_row.get("payload_json"))
                if (
                    str(n_payload.get("source") or "").strip() != "automation_completion"
                    or bool(n_payload.get("personal_private_group_notice"))
                ):
                    raise HTTPException(
                        status_code=403,
                        detail={
                            "code": "card_media_source_not_allowed",
                            "message": "Automation notification source is not eligible for card media.",
                        },
                    )
                user_id = user_id or str(n_row.get("user_id") or "").strip()
                bound_workspace_id = str(n_row.get("workspace_id") or "").strip() or None
                bound_thread_id = _normalize_uuid(n_row.get("conversation_thread_id"))
                await _enforce_outbound_refusal(bound_thread_id)

                card_obj = n_payload.get("card")
                if not isinstance(card_obj, Mapping):
                    raise HTTPException(
                        status_code=404,
                        detail={
                            "code": "card_media_not_found",
                            "message": "Persisted completion summary card not found.",
                        },
                    )
                card_ws_paths, card_resp_keys = extract_card_image_refs(
                    card_obj,
                    bound_workspace_id=bound_workspace_id,
                    bound_thread_id=bound_thread_id,
                )

                if parsed.kind == "workspace_file":
                    if not bound_workspace_id:
                        raise HTTPException(
                            status_code=403,
                            detail={
                                "code": "card_media_workspace_missing",
                                "message": "Bound workspace could not be resolved.",
                            },
                        )
                    if parsed.rel_path not in card_ws_paths:
                        raise HTTPException(
                            status_code=404,
                            detail={
                                "code": "card_media_not_referenced",
                                "message": "Image path is not referenced by this persisted card.",
                            },
                        )
                else:
                    if (
                        not bound_thread_id
                        or not parsed.thread_id
                        or parsed.thread_id.lower() != bound_thread_id.lower()
                    ):
                        raise HTTPException(
                            status_code=403,
                            detail={
                                "code": "card_media_thread_mismatch",
                                "message": "Response image does not belong to the bound thread.",
                            },
                        )
                    if parsed.object_key not in card_resp_keys:
                        raise HTTPException(
                            status_code=404,
                            detail={
                                "code": "card_media_not_referenced",
                                "message": "Response image is not referenced by this persisted card.",
                            },
                        )
                    replay_keys = await _load_thread_replay_facts_image_keys(
                        cur, bound_thread_id
                    )
                    if parsed.object_key not in replay_keys:
                        raise HTTPException(
                            status_code=404,
                            detail={
                                "code": "card_media_not_found",
                                "message": "Response image is not recorded in thread replay_facts.",
                            },
                        )

            # Chain C: conversation replies, replay, and :imgfix.
            elif kind in ("agent_send", "fallback"):
                bound_thread_id = _normalize_uuid(d_row.get("thread_id"))
                run_id = _normalize_uuid(d_row.get("run_id"))
                if not user_id or bound_thread_id is None or run_id is None:
                    raise HTTPException(
                        status_code=403,
                        detail={
                            "code": "card_media_delivery_invalid",
                            "message": "Conversation delivery is missing user_id, thread_id, or run_id.",
                        },
                    )
                await cur.execute(
                    """
                    SELECT conversation_response_id::text AS conversation_response_id,
                           conversation_thread_id::text AS thread_id,
                           metadata,
                           replay_facts
                    FROM conversation_responses
                    WHERE conversation_response_id = %s::uuid
                    """,
                    (run_id,),
                )
                run_row = await cur.fetchone()
                if (
                    not run_row
                    or str(run_row.get("thread_id") or "").strip().lower()
                    != bound_thread_id.lower()
                ):
                    raise HTTPException(
                        status_code=404,
                        detail={
                            "code": "card_media_not_found",
                            "message": "Run record not found for delivery thread.",
                        },
                    )
                run_row = dict(run_row)
                if is_run_row_outbound_blocked(run_row):
                    raise HTTPException(
                        status_code=403,
                        detail={
                            "code": "card_media_outbound_blocked",
                            "message": "Run is outbound-blocked for media delivery.",
                        },
                    )
                await cur.execute(
                    """
                    SELECT workspace_id::text AS workspace_id
                    FROM conversation_threads
                    WHERE conversation_thread_id = %s::uuid
                    """,
                    (bound_thread_id,),
                )
                th_row = await cur.fetchone()
                if not th_row:
                    raise HTTPException(
                        status_code=404,
                        detail={
                            "code": "card_media_not_found",
                            "message": "Conversation thread not found.",
                        },
                    )
                ws_val = str(th_row.get("workspace_id") or "").strip()
                bound_workspace_id = ws_val or get_home_workspace_id(user_id)

                if parsed.kind == "workspace_file":
                    if not bound_workspace_id or not parsed.rel_path:
                        raise HTTPException(
                            status_code=403,
                            detail={
                                "code": "card_media_workspace_missing",
                                "message": "Bound workspace could not be resolved.",
                            },
                        )
                    recorded_entry = _find_turn_deliverable_entry(
                        run_row,
                        workspace_id=bound_workspace_id,
                        rel_path=parsed.rel_path,
                    )
                else:
                    if (
                        not parsed.thread_id
                        or parsed.thread_id.lower() != bound_thread_id.lower()
                    ):
                        raise HTTPException(
                            status_code=403,
                            detail={
                                "code": "card_media_thread_mismatch",
                                "message": "Response image does not belong to the delivery thread.",
                            },
                        )
                    run_replay_keys = _extract_replay_facts_response_image_keys(
                        [run_row.get("replay_facts")],
                        thread_id=bound_thread_id,
                    )
                    if parsed.object_key not in run_replay_keys:
                        raise HTTPException(
                            status_code=404,
                            detail={
                                "code": "card_media_not_found",
                                "message": "Response image is not recorded in this turn's replay_facts.",
                            },
                        )
            else:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "card_media_kind_not_allowed",
                        "message": f"Delivery kind {kind!r} is not eligible for card media.",
                    },
                )

            # Perform the actual byte read while DB connection is available for offline backup.
            if parsed.kind == "workspace_file":
                assert bound_workspace_id is not None and parsed.rel_path is not None
                raw_bytes = await _read_workspace_image_bytes(
                    workspace_id=bound_workspace_id,
                    rel_path=parsed.rel_path,
                    user_id=user_id,
                    recorded_entry=recorded_entry,
                    conn=owned_conn,
                    get_live_sandbox_fn=get_live_sandbox_fn,
                    versioned_reader_fn=versioned_reader_fn,
                    offline_backup_reader_fn=offline_backup_reader_fn,
                )
            else:
                assert parsed.object_key is not None
                size_fn = private_media_size_fn or _controlled_object_size
                obj_size = await asyncio.to_thread(size_fn, parsed.object_key)
                if obj_size is not None and obj_size > CARD_MEDIA_MAX_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail={
                            "code": "card_media_too_large",
                            "message": "Card media file exceeds 10 MiB limit.",
                        },
                    )
                reader_fn = read_private_media_fn or read_controlled_object_bytes
                raw_bytes_opt = await asyncio.to_thread(reader_fn, parsed.object_key)
                if raw_bytes_opt is None:
                    raise HTTPException(
                        status_code=404,
                        detail={
                            "code": "card_media_not_found",
                            "message": "Response image object not found.",
                        },
                    )
                raw_bytes = bytes(raw_bytes_opt)

    if len(raw_bytes) > CARD_MEDIA_MAX_BYTES:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "card_media_too_large",
                "message": "Card media file exceeds 10 MiB limit.",
            },
        )
    if not validate_deliverable_magic_bytes(parsed.filename, raw_bytes):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "card_media_magic_mismatch",
                "message": "Image header magic bytes do not match file extension.",
            },
        )

    mime_type = guess_deliverable_mime_type(parsed.filename)
    return raw_bytes, mime_type, parsed.filename
