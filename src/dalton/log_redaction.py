"""Dalton supplementary credential query names and log-text redaction helpers.

Upstream ``src.utils.error_text.is_credential_param`` already covers the
standard credential names (``ticket``, ``code``, ``state``, ``grant``, ``jwt``,
``sig``, ``auth``, ``key``, ``api_key``, ``apikey``) and substrings (``token``
— covering ``token``, ``dl_token``, ``share_token`` — ``signature``, ``secret``,
``password``, ``credential``, ``accesskey``).

This module stays stdlib-only so ``src.utils.error_text`` and
``src.observability.private_query`` can call it during logging setup without
importing FastAPI or server modules.
"""

from __future__ import annotations

import re
from urllib.parse import unquote

from src.dalton.private_bucket_urls import redact_share_token_in_text

#: Dalton-unique query parameter names (normalized: lower-case, ``-`` -> ``_``)
#: not covered by upstream ``src.utils.error_text._CREDENTIAL_NAMES`` or
#: ``_CREDENTIAL_PARTS``.
#: - ``req_id``: MCP OAuth consent opaque secret (``/oauth/mcp/consent?req_id=...``).
DALTON_EXTRA_CREDENTIAL_PARAM_NAMES: frozenset[str] = frozenset({
    "req_id",
})

DOWNLOAD_TICKET_ROUTE_PATH = "/api/v1/dalton/workspace-files/download"
_URL_WITH_QUERY_RE = re.compile(r"[^\s]+\?[^\s]*")
_MULTI_SLASH_RE = re.compile(r"/+")
_MCP_CONSENT_REQ_ID_PATH_RE = re.compile(r"(/api/v1/oauth/mcp/consent/)[^/?#\s\"'<>]+")


def _decode_percent_layers(text: str) -> str:
    decoded = text
    for _ in range(4):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    return decoded


def is_download_ticket_path(path: str) -> bool:
    """Return True iff ``path`` targets the download-ticket redemption route.

    Handles optional mount prefixes, trailing/duplicate slashes, full URLs,
    and percent-encoded path characters so URL-encoded bypasses cannot evade
    query-string stripping in access logs or OpenTelemetry spans.
    """
    if not isinstance(path, str) or not path:
        return False
    decoded = _decode_percent_layers(path)
    normalized = _MULTI_SLASH_RE.sub("/", decoded).rstrip("/")
    return (
        normalized == DOWNLOAD_TICKET_ROUTE_PATH
        or normalized.endswith(DOWNLOAD_TICKET_ROUTE_PATH)
        or f"{DOWNLOAD_TICKET_ROUTE_PATH}/" in f"{normalized}/"
    )


def strip_download_ticket_target(target: str) -> str:
    """Truncate a structured request target or URL at the first ``?`` when it hits the redemption route.

    Unlike regex token matching, this cuts at the very first ``?`` regardless of
    raw quotes, angle brackets, hashes, or other characters inside the query string.
    """
    if not isinstance(target, str) or "?" not in target:
        return target
    path_part, _sep, _query_part = target.partition("?")
    if not any(ch.isspace() for ch in path_part) and is_download_ticket_path(path_part):
        return path_part
    return target


def strip_download_ticket_route_queries(text: str) -> str:
    """Drop the entire ``?<query>`` for any download-ticket redemption URL in ``text``."""
    if not isinstance(text, str) or "?" not in text:
        return text
    stripped = strip_download_ticket_target(text)
    if stripped != text:
        return stripped

    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        path_part, _sep, _query_part = token.partition("?")
        clean_path = path_part.lstrip("\"'<(")
        if is_download_ticket_path(clean_path):
            return path_part
        return token

    return _URL_WITH_QUERY_RE.sub(_replace, text)


def redact_dalton_log_text(text: str) -> str:
    """Apply Dalton-specific path/query redactions not covered by upstream ``redact_credentials``.

    Runs after upstream ``redact_credentials`` / ``redact_key_shapes`` in
    ``CredentialLogFilter``:
    - Strips the entire query on download-ticket redemption URLs (including raw quotes).
    - Redacts share page paths (``/s/<tok>``, ``/a/<tok>``), ``/api/v1/public/shared/<tok>``,
      and ``/og-meta?path=/s/<tok>``.
    - Folds MCP OAuth consent path secret (``/api/v1/oauth/mcp/consent/<req_id>``).
    """
    if not isinstance(text, str) or not text:
        return text
    cleaned = strip_download_ticket_route_queries(text) if "?" in text else text
    if "/oauth/mcp/consent/" in cleaned:
        cleaned = _MCP_CONSENT_REQ_ID_PATH_RE.sub(r"\1{req_id}", cleaned)
    return redact_share_token_in_text(cleaned)
