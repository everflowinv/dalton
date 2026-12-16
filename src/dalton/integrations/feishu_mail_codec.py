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
    "decode_feishu_b64_text",
    "format_feishu_address",
    "format_feishu_address_list",
    "pad_b64url",
]
