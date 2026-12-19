"""Pure-stdlib Feishu Mail Base64URL decoding and address formatting helpers.

Shared as a single source of truth between backend integrations
(``src/dalton/integrations/google_mail.py``) and host-side ingest scripts.
Zero third-party dependencies.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
import re
from email.errors import HeaderParseError
from email.headerregistry import Address
from typing import Any

_B64URL_ONLY_RE = re.compile(r"^[A-Za-z0-9_-]+=*$")
FEISHU_MAIL_MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024


class BoundedAttachmentCollector:
    """Enforce the shared 20 MiB ceiling and completeness checks on streamed Feishu attachments."""

    def __init__(
        self,
        *,
        max_bytes: int = FEISHU_MAIL_MAX_ATTACHMENT_BYTES,
        content_length_header: str | None = None,
    ) -> None:
        self.max_bytes = int(max_bytes)
        raw_cl = str(content_length_header or "").strip()
        self.expected_len: int | None = int(raw_cl) if raw_cl.isdigit() else None
        self._buf = bytearray()
        self._exceeded = self.expected_len is not None and self.expected_len > self.max_bytes

    @property
    def header_exceeds_limit(self) -> bool:
        return self._exceeded

    def remaining_budget(self) -> int:
        return max(0, self.max_bytes + 1 - len(self._buf))

    def feed(self, chunk: bytes) -> bool:
        if not chunk:
            return not self._exceeded
        self._buf.extend(chunk)
        if len(self._buf) > self.max_bytes:
            self._exceeded = True
            return False
        return True

    def finish(
        self,
        *,
        remaining_len: int | None = None,
        chunked: bool = False,
    ) -> tuple[str | None, bytes]:
        if self._exceeded or len(self._buf) > self.max_bytes:
            return "too_large", b""
        raw = bytes(self._buf)
        if self.expected_len is not None and len(raw) < self.expected_len:
            return "truncated", b""
        if isinstance(remaining_len, int) and remaining_len > 0:
            return "truncated", b""
        if self.expected_len is None and not raw and not chunked:
            return "empty", b""
        return None, raw


def pad_b64url(raw_b64url: str | None) -> str:
    """Strip whitespace and pad a Base64URL string with trailing ``=`` for ``urlsafe_b64decode``."""
    cleaned = "".join(str(raw_b64url or "").split())
    if not cleaned:
        return ""
    return cleaned + ("=" * ((-len(cleaned)) % 4))


def decode_feishu_b64_text(raw_text: str | None, *, is_html: bool = False) -> str:
    """Decode a Feishu Base64URL ``body_plain_text`` or ``body_html`` string, preserving plain text."""
    text = str(raw_text or "").strip()
    if not text:
        return ""
    if is_html and "<" in text:
        return text
    padded = pad_b64url(text)
    if not _B64URL_ONLY_RE.match(padded):
        return text
    try:
        decoded_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
        decoded = decoded_bytes.decode("utf-8")
    except (ValueError, UnicodeDecodeError, UnicodeEncodeError):
        return text
    if any(ord(ch) < 32 and ch not in ("\t", "\n", "\r") for ch in decoded):
        return text
    return decoded


def format_feishu_address(entry: Mapping[str, Any] | None) -> tuple[str, str]:
    """Format one Feishu address dict into ``(display_header, lower_addr)`` without RFC 2047 encoding."""
    if not isinstance(entry, Mapping):
        return "", ""
    addr = str(entry.get("mail_address") or entry.get("email") or "").strip()
    name = str(entry.get("name") or "").strip()
    if name and addr:
        try:
            return str(Address(display_name=name, addr_spec=addr)), addr.lower()
        except (HeaderParseError, ValueError, IndexError):
            return addr, addr.lower()
    return addr or name, addr.lower()


def format_feishu_address_list(raw: Any) -> str:
    """Format a single Feishu address dict or sequence of address dicts as a comma-separated string."""
    if isinstance(raw, Mapping):
        entries: Sequence[Any] = (raw,)
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
        entries = raw
    else:
        return ""
    formatted: list[str] = []
    for entry in entries:
        header, _ = format_feishu_address(entry)
        if header:
            formatted.append(header)
    return ", ".join(formatted)


__all__ = [
    "BoundedAttachmentCollector",
    "FEISHU_MAIL_MAX_ATTACHMENT_BYTES",
    "decode_feishu_b64_text",
    "format_feishu_address",
    "format_feishu_address_list",
    "pad_b64url",
]
