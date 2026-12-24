"""Parent-turn attachment inspection, validation, and loading for fresh eyes.

Reuses upstream attachment helpers (``kind_of_mime``, ``declared_type``,
``_modalities``, ``_accepted_images``, ``usable_image``, ``NATIVE_MAX_BYTES``,
``INLINE_UNSAVED_PDF_MAX_BYTES``, and ``inject_multimodal_context``). Only entries
already authorized in the parent turn's ``conversation_queries.metadata["attachments"]``
may be attached.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
import logging
from pathlib import Path
from typing import Any, Literal

from fastapi import HTTPException

from harness.agent.middleware.file_operations.image_fit import (
    UnreadableImage,
    identify_image,
    usable_image,
)
from src.dalton.chat_upload_storage import iter_stored_object_chunks
from src.dalton.database import chat_uploads as chat_uploads_db
from src.llms.claude_code import is_claude_code_model
from src.server.database import chat_attachments as chat_att_db
from src.server.handlers.chat.attachments import _accepted_images, _modalities
from src.server.models.chat_attachment import (
    NATIVE_MAX_BYTES,
    InlineSource,
    TurnAttachment,
    declared_type,
    kind_of_mime,
)
from src.server.utils.multimodal_context import (
    INLINE_UNSAVED_PDF_MAX_BYTES,
    inject_multimodal_context,
    pdf_page_count,
)
from src.utils.storage import get_bytes

logger = logging.getLogger(__name__)

FreshEyesAttachmentKind = Literal["image", "pdf", "text", "unsupported"]

TEXT_MAX_BYTES = 512 * 1024

TEXT_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".md",
        ".markdown",
        ".csv",
        ".tsv",
        ".json",
        ".yaml",
        ".yml",
        ".xml",
        ".py",
        ".sql",
        ".txt",
        ".log",
        ".ini",
        ".toml",
        ".html",
        ".htm",
        ".js",
        ".ts",
        ".tsx",
        ".jsx",
        ".sh",
    }
)


def _entry_mime(entry: Mapping[str, Any], name: str) -> str:
    raw_mime = str(entry.get("mime_type") or "").strip()
    if raw_mime:
        return declared_type(raw_mime, name)
    hint = str(entry.get("type") or "").strip().lower()
    if hint == "pdf":
        return "application/pdf"
    if hint == "image":
        guessed = declared_type(None, name)
        return guessed if kind_of_mime(guessed) == "image" else "image/png"
    return declared_type(None, name)


def _has_source(entry: Mapping[str, Any]) -> bool:
    if entry.get("missing"):
        return False
    return bool(
        str(entry.get("object_key") or "").strip()
        or str(entry.get("attachment_id") or "").strip()
        or str(entry.get("upload_id") or "").strip()
    )


def classify_attachment(entry: Mapping[str, Any], index: int) -> dict[str, Any]:
    """Classify one parent-turn attachment metadata entry for ``GET /options``."""
    name = str(entry.get("name") or f"attachment-{index}").strip() or f"attachment-{index}"
    mime_type = _entry_mime(entry, name)
    try:
        size = max(0, int(entry.get("size") or 0))
    except (TypeError, ValueError):
        size = 0

    kind: FreshEyesAttachmentKind = "unsupported"
    if _has_source(entry):
        base_kind = kind_of_mime(mime_type)
        ext = Path(name).suffix.lower()
        if base_kind == "image" and size <= NATIVE_MAX_BYTES:
            kind = "image"
        elif base_kind == "pdf" and size <= INLINE_UNSAVED_PDF_MAX_BYTES:
            kind = "pdf"
        elif (mime_type.startswith("text/") or ext in TEXT_EXTENSIONS) and size <= TEXT_MAX_BYTES:
            kind = "text"

    return {
        "index": index,
        "name": name,
        "mime_type": mime_type,
        "size": size,
        "kind": kind,
    }


def list_option_attachments(parent_entries: Sequence[Any]) -> list[dict[str, Any]]:
    """Build the ``attachments`` array returned by ``GET /options``."""
    return [
        classify_attachment(entry, idx)
        for idx, entry in enumerate(parent_entries)
        if isinstance(entry, Mapping)
    ]


def resolve_selected_attachments(
    parent_entries: Sequence[Any],
    attachment_indexes: Sequence[int],
    *,
    effective_model: str,
    config: Any,
    sender_id: str | None = None,
) -> list[dict[str, Any]]:
    """Validate selected parent-turn indexes against size/type and model modalities."""
    if not attachment_indexes:
        return []

    seen: set[int] = set()
    selected: list[dict[str, Any]] = []
    modalities = set(_modalities(effective_model, config))

    for raw_idx in attachment_indexes:
        if isinstance(raw_idx, bool) or not isinstance(raw_idx, int):
            raise HTTPException(status_code=400, detail=f"Invalid attachment index: {raw_idx!r}")
        if raw_idx in seen:
            continue
        seen.add(raw_idx)
        if raw_idx < 0 or raw_idx >= len(parent_entries):
            raise HTTPException(status_code=400, detail=f"Attachment index out of range: {raw_idx}")
        entry = parent_entries[raw_idx]
        if not isinstance(entry, Mapping):
            raise HTTPException(status_code=400, detail=f"Attachment {raw_idx} is unavailable")
        info = classify_attachment(entry, raw_idx)
        name = info["name"]
        kind = info["kind"]
        mime_type = info["mime_type"]
        if kind == "unsupported":
            raise HTTPException(status_code=400, detail=f"这份附件无法带入：{name}")
        if kind == "image" and "image" not in modalities:
            raise HTTPException(status_code=400, detail=f"所选模型不支持图片附件：{name}")
        if kind == "pdf" and "pdf" not in modalities:
            raise HTTPException(status_code=400, detail=f"所选模型不支持 PDF 附件：{name}")

        ref: dict[str, Any] = {
            "index": raw_idx,
            "name": name,
            "mime_type": mime_type,
            "size": info["size"],
            "kind": kind,
        }
        if sender_id:
            ref["sender_id"] = str(sender_id)
        if upload_id := str(entry.get("upload_id") or "").strip():
            ref["upload_id"] = upload_id
        if att_id := str(entry.get("attachment_id") or "").strip():
            ref["attachment_id"] = att_id
        if obj_key := str(entry.get("object_key") or "").strip():
            ref["object_key"] = obj_key
        selected.append(ref)

    return selected


def _read_chat_upload_bounded(object_key: str, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    for chunk in iter_stored_object_chunks(object_key):
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"Upload exceeded max allowed size ({max_bytes} bytes)")
        chunks.append(chunk)
    return b"".join(chunks)


async def _read_ref_bytes(ref: Mapping[str, Any], user_id: str, max_bytes: int) -> bytes:
    """Load bytes strictly by owner/sender identity without falling back to ``object_key``."""
    lookup_owner = str(ref.get("sender_id") or user_id).strip() or user_id
    name = str(ref.get("name") or ref.get("upload_id") or ref.get("attachment_id") or "unknown")

    upload_id = str(ref.get("upload_id") or "").strip()
    if upload_id:
        row = await chat_uploads_db.get_upload(upload_id)
        if (
            row is None
            or str(row.get("user_id") or "") != lookup_owner
            or row.get("state") != "ready"
            or row.get("cleaned_at") is not None
            or not row.get("object_key")
        ):
            raise HTTPException(status_code=400, detail=f"这份附件无法带入：{name}")
        try:
            return await asyncio.to_thread(
                _read_chat_upload_bounded, str(row["object_key"]), max_bytes
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"这份附件无法带入：{name}") from exc

    att_id = str(ref.get("attachment_id") or "").strip()
    if att_id:
        rows = await chat_att_db.find_for_turn([att_id], lookup_owner)
        if not rows:
            raise HTTPException(status_code=400, detail=f"这份附件无法带入：{name}")
        row = rows[0]
        if row.get("has_content"):
            data = await chat_att_db.get_content(att_id)
            if data is not None:
                return data
        if row.get("object_key"):
            data = await asyncio.to_thread(get_bytes, str(row["object_key"]))
            if data is not None:
                return data
        raise HTTPException(status_code=400, detail=f"这份附件无法带入：{name}")

    obj_key = str(ref.get("object_key") or "").strip()
    if obj_key:
        data = await asyncio.to_thread(get_bytes, obj_key)
        if data is not None:
            return data
    raise HTTPException(status_code=400, detail=f"这份附件无法带入：{name}")


def max_bytes_for_kind(kind: str) -> int:
    if kind == "pdf":
        return INLINE_UNSAVED_PDF_MAX_BYTES
    if kind == "image":
        return NATIVE_MAX_BYTES
    return TEXT_MAX_BYTES


def build_native_attachment(
    kind: str,
    name: str,
    mime_type: str,
    raw: bytes,
    *,
    effective_model: str | None = None,
    config: Any = None,
) -> TurnAttachment:
    """Validate native image/PDF bytes and return a ``TurnAttachment`` (with PDF page count)."""
    if kind == "image":
        accepted_images = (
            _accepted_images(effective_model, config)
            if (effective_model or config)
            else frozenset()
        )
        if accepted_images and not usable_image(raw, accepted_images):
            raise HTTPException(
                status_code=400, detail=f"所选模型不支持图片附件：{name}"
            )
        if effective_model and is_claude_code_model(effective_model):
            # That path has no conversion step, so only the common formats go through.
            try:
                mime_type = identify_image(raw)
            except UnreadableImage as exc:
                raise HTTPException(
                    status_code=400, detail=f"所选模型不支持图片附件：{name}"
                ) from exc
        return TurnAttachment(
            name=name,
            mime_type=mime_type,
            size=len(raw),
            source=InlineSource(raw),
            route="native",
        )
    if kind == "pdf":
        return TurnAttachment(
            name=name,
            mime_type=mime_type,
            size=len(raw),
            source=InlineSource(raw),
            route="native",
            pages=pdf_page_count(raw),
        )
    raise HTTPException(status_code=400, detail=f"这份附件无法带入：{name}")


async def build_user_message_with_attachments(
    question: str,
    attachment_refs: Sequence[Mapping[str, Any]],
    *,
    user_id: str,
    effective_model: str | None = None,
    config: Any = None,
) -> dict[str, Any]:
    """Build the single user message with native image/PDF blocks and strict UTF-8 text files."""
    if not attachment_refs:
        return {"role": "user", "content": str(question)}

    text_sections: list[str] = [str(question)]
    native_atts: list[TurnAttachment] = []

    for ref in attachment_refs:
        kind = str(ref.get("kind") or "unsupported")
        name = str(ref.get("name") or "file")
        mime_type = str(ref.get("mime_type") or "application/octet-stream")
        cap = max_bytes_for_kind(kind)
        raw = await _read_ref_bytes(ref, user_id, cap)
        if len(raw) > cap:
            raise HTTPException(status_code=400, detail=f"这份附件无法带入：{name}")

        if kind == "text":
            try:
                decoded = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise HTTPException(
                    status_code=400, detail=f"这份附件无法带入：{name}"
                ) from exc
            text_sections.append(f"[Attached file: {name}]\n{decoded}")
        elif kind in ("image", "pdf"):
            native_atts.append(
                await asyncio.to_thread(
                    build_native_attachment,
                    kind,
                    name,
                    mime_type,
                    raw,
                    effective_model=effective_model,
                    config=config,
                )
            )
        else:
            raise HTTPException(status_code=400, detail=f"这份附件无法带入：{name}")

    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "\n\n".join(text_sections)}
    ]
    if native_atts:
        inject_multimodal_context(messages, native_atts)
    return messages[0]
