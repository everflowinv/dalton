"""Messages without the data of the images and files they carry.

Replay, transcripts and search read a stored slice for its text and block
types, never for an attachment's data, which made up nearly all of the slices
of a thread that reads many images: too much for the window's trim to check
in time, so the thread's messages were never trimmed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, TypeVar

from langchain_core.messages import AnyMessage

from src.llms import attachment_payload
from src.llms.attachment_payload import ATTACHMENT_BLOCK_TYPES

#: The code that decides what is taken out, for the key of the stored slices.
SOURCES = (Path(__file__).resolve(), Path(attachment_payload.__file__).resolve())

_MessageT = TypeVar("_MessageT", bound=AnyMessage)


def _strip_block(block: Any) -> Any:
    """Return ``block`` with inline base64 payload cleared, or ``block`` itself."""
    if not isinstance(block, dict) or block.get("type") not in ATTACHMENT_BLOCK_TYPES:
        return block

    updated: dict[str, Any] | None = None

    if block.get("type") == "image_url":
        image_url = block.get("image_url")
        if isinstance(image_url, dict):
            url = image_url.get("url")
            if isinstance(url, str) and url.startswith("data:") and ";base64," in url:
                header, data = url.split(";base64,", 1)
                if data:
                    updated = dict(block)
                    updated["image_url"] = {**image_url, "url": f"{header};base64,"}

    base64_value = block.get("base64")
    if isinstance(base64_value, (str, bytes)) and base64_value:
        updated = dict(block) if updated is None else updated
        updated["base64"] = ""

    source = block.get("source")
    if isinstance(source, dict) and source.get("type") == "base64":
        data = source.get("data")
        if isinstance(data, (str, bytes)) and data:
            updated = dict(block) if updated is None else updated
            updated["source"] = {**source, "data": ""}

    return block if updated is None else updated


def strip_attachment_bytes(message: _MessageT) -> _MessageT:
    """Return a copy of ``message`` with inline image/file bytes cleared.

    Preserves block types, MIME metadata, filenames, page counts, non-data
    URLs, and ``additional_kwargs``. Returns ``message`` unchanged when it
    carries no inline attachment bytes.
    """
    content = message.content
    if not isinstance(content, list):
        return message

    new_blocks = [_strip_block(block) for block in content]
    if all(new is old for new, old in zip(new_blocks, content)):
        return message
    return message.model_copy(update={"content": new_blocks})
