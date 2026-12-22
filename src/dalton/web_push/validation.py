"""Validation rules for browser Web Push subscription endpoints and keys."""

from __future__ import annotations

import base64
import re
from urllib.parse import urlsplit

MAX_ENDPOINT_LENGTH = 2048

_ALLOWED_EXACT_HOSTS = frozenset(
    {
        "web.push.apple.com",
        "fcm.googleapis.com",
    }
)
_ALLOWED_SUFFIX_HOSTS = (
    ".push.apple.com",
    ".push.services.mozilla.com",
    ".notify.windows.com",
)
_HOST_CHARS_RE = re.compile(r"^[a-z0-9.-]+$")
_P256DH_BYTE_LENGTH = 65  # Uncompressed P-256 point: 0x04 || X(32) || Y(32)
_AUTH_BYTE_LENGTH = 16  # RFC 8291 auth secret


def _decode_base64url(value: str) -> bytes:
    """Decode base64url (or standard base64) strictly without silently dropping junk."""
    if not value or any(ch.isspace() for ch in value):
        raise ValueError("Key must be non-empty base64url")
    normalized = value.replace("-", "+").replace("_", "/")
    pad = (-len(normalized)) % 4
    if pad == 3:
        raise ValueError("Invalid base64url padding")
    try:
        return base64.b64decode(normalized + ("=" * pad), validate=True)
    except Exception as exc:
        raise ValueError("Invalid base64url encoding") from exc


def is_allowed_push_host(host: str) -> bool:
    """Return True when ``host`` matches the four supported push services."""
    if not host or host.startswith(".") or host.endswith(".") or ".." in host:
        return False
    if not _HOST_CHARS_RE.match(host):
        return False
    if host in _ALLOWED_EXACT_HOSTS:
        return True
    return any(host.endswith(suffix) and len(host) > len(suffix) for suffix in _ALLOWED_SUFFIX_HOSTS)


def validate_endpoint(endpoint: str) -> str:
    """Validate a Web Push endpoint URL (HTTPS, port 443, allowlisted push host)."""
    raw = (endpoint or "").strip()
    if not raw or len(raw) > MAX_ENDPOINT_LENGTH:
        raise ValueError("Push endpoint must be a non-empty URL")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError("Push endpoint contains control characters")
    parsed = urlsplit(raw)
    if parsed.scheme.lower() != "https":
        raise ValueError("Push endpoint must use https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Push endpoint must not include credentials")
    if parsed.fragment:
        raise ValueError("Push endpoint must not include a fragment")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Push endpoint has an invalid port") from exc
    if port is not None and port != 443:
        raise ValueError("Push endpoint must use port 443")
    host = (parsed.hostname or "").lower()
    if not is_allowed_push_host(host):
        raise ValueError(f"Push endpoint host is not allowed: {host!r}")
    return raw


def validate_subscription_keys(p256dh: str, auth: str) -> tuple[str, str]:
    """Validate Web Push ``p256dh`` (65-byte uncompressed P-256 point) and ``auth`` (16 bytes)."""
    raw_p256dh = (p256dh or "").strip()
    raw_auth = (auth or "").strip()
    p256dh_bytes = _decode_base64url(raw_p256dh)
    if len(p256dh_bytes) != _P256DH_BYTE_LENGTH or p256dh_bytes[0] != 0x04:
        raise ValueError("Invalid p256dh key length or format")
    auth_bytes = _decode_base64url(raw_auth)
    if len(auth_bytes) != _AUTH_BYTE_LENGTH:
        raise ValueError("Invalid auth key length")
    return raw_p256dh, raw_auth
