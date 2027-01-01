"""Short-lived (60s) HMAC download tickets for authenticated large workspace files (§1.3 #4).

When ``STORAGE_BROWSER_ENDPOINT_URL`` is unset (for example, an internal MinIO
endpoint ``http://minio:9000`` unreachable from browsers), presigned browser
links are skipped and ``/files/download-url`` issues a 60-second reusable
HMAC-SHA256 ticket (``dl_token``) for owner files larger than
``LIVE_LINK_MIN_BYTES`` (8 MiB). The browser follows a plain ``GET`` to
``/api/v1/dalton/workspace-files/download?dl_token=...`` so the file streams
directly to disk without buffering in tab memory.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import time
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException

from src.dalton import signed_ticket
from src.dalton.settings import (
    get_internal_service_token,
    get_jwt_signing_secret,
)
from src.server.database.workspace_file import get_file_locator
from src.server.services.workspace_file_containment import read_contained_sandbox_ranges

logger = logging.getLogger(__name__)

DOWNLOAD_TICKET_VERSION = 1
DOWNLOAD_TICKET_TYP = "wsfile_dl"
DOWNLOAD_TICKET_TTL_SECONDS = 60
DOWNLOAD_TICKET_CLOCK_SKEW_SECONDS = 5
DRIVE_DOWNLOAD_TICKET_TYP = "drive_dl"
DOWNLOAD_TICKET_HMAC_DOMAIN = b"dalton-wsfile-download-ticket-v1"
DOWNLOAD_TICKET_MIN_BYTES = 8 * 1024 * 1024  # matches download_link.LIVE_LINK_MIN_BYTES
INVALID_DOWNLOAD_TICKET_DETAIL = "Invalid or expired download ticket"


@dataclass(frozen=True)
class DownloadTicketClaims:
    """Verified claims from a ``dl_token`` query parameter."""

    user_id: str
    workspace_id: str
    path: str
    backup_ok: bool
    expires_at: int
    nonce: str


def _derive_ticket_hmac_key() -> bytes | None:
    """Derive domain-separated HMAC-SHA256 key from existing server secrets.

    Seed priority (first non-empty):
    1. ``JWT_SIGNING_SECRET`` (``get_jwt_signing_secret()``)
    2. ``INTERNAL_SERVICE_TOKEN`` (``get_internal_service_token()``)

    Returns ``None`` if both are unset/empty (no new env var required;
    download tickets are simply not issued).
    """
    seed = (
        get_jwt_signing_secret()
        or get_internal_service_token()
    )
    if not seed:
        return None
    return hmac.new(
        seed.encode("utf-8"), DOWNLOAD_TICKET_HMAC_DOMAIN, hashlib.sha256
    ).digest()


def has_browser_endpoint_url() -> bool:
    """Return True iff ``STORAGE_BROWSER_ENDPOINT_URL`` is configured and non-empty."""
    if "STORAGE_BROWSER_ENDPOINT_URL" in os.environ:
        return bool((os.environ.get("STORAGE_BROWSER_ENDPOINT_URL") or "").strip())
    from src.utils.storage.s3_client import StorageConfig

    return bool((getattr(StorageConfig, "BROWSER_ENDPOINT_URL", None) or "").strip())


def issue_download_ticket(
    *,
    user_id: str,
    workspace_id: str,
    path: str,
    backup_ok: bool,
    ttl_seconds: int = DOWNLOAD_TICKET_TTL_SECONDS,
    now: int | None = None,
) -> str | None:
    """Mint a reusable 60-second HMAC-SHA256 download ticket, or ``None`` if no key."""
    hmac_key = _derive_ticket_hmac_key()
    if hmac_key is None:
        return None

    uid = str(user_id or "").strip()
    ws = str(workspace_id or "").strip()
    raw_path = str(path or "")
    if not uid or not ws or not raw_path:
        return None

    issued_at = int(time.time()) if now is None else int(now)
    ttl = max(1, int(ttl_seconds))
    payload = {
        "v": DOWNLOAD_TICKET_VERSION,
        "uid": uid,
        "ws": ws,
        "path": raw_path,
        "backup_ok": bool(backup_ok),
        "exp": issued_at + ttl,
        "nonce": secrets.token_urlsafe(16),
    }
    return signed_ticket.sign(payload, key=hmac_key, purpose=DOWNLOAD_TICKET_TYP)


def _reject() -> HTTPException:
    return HTTPException(status_code=401, detail=INVALID_DOWNLOAD_TICKET_DETAIL)


def _verified_payload(token: str, *, purpose: str, now: int | None) -> dict[str, Any]:
    """The claims of a ticket signed for ``purpose``; the uniform 401 otherwise."""
    hmac_key = _derive_ticket_hmac_key()
    if hmac_key is None:
        raise _reject()
    # Accepted up to DOWNLOAD_TICKET_CLOCK_SKEW_SECONDS past ``exp`` (``now <= exp + skew``).
    payload = signed_ticket.verify(
        str(token or "").strip(),
        key=hmac_key,
        purpose=purpose,
        now=now,
        grace_s=DOWNLOAD_TICKET_CLOCK_SKEW_SECONDS + 1,
    )
    if payload is None:
        raise _reject()
    return payload


def verify_download_ticket(
    token: str,
    *,
    now: int | None = None,
) -> DownloadTicketClaims:
    """Verify ``dl_token`` and return claims; raise uniform 401 on any failure."""
    payload = _verified_payload(token, purpose=DOWNLOAD_TICKET_TYP, now=now)
    if payload.get("v") != DOWNLOAD_TICKET_VERSION:
        raise _reject()

    uid = payload.get("uid")
    ws = payload.get("ws")
    raw_path = payload.get("path")
    backup_ok = payload.get("backup_ok")
    exp = payload.get("exp")
    nonce = payload.get("nonce")

    if (
        not isinstance(uid, str)
        or not uid.strip()
        or not isinstance(ws, str)
        or not ws.strip()
        or not isinstance(raw_path, str)
        or not raw_path
        or not isinstance(backup_ok, bool)
        or not isinstance(nonce, str)
        or not nonce.strip()
    ):
        raise _reject()

    return DownloadTicketClaims(
        user_id=uid.strip(),
        workspace_id=ws.strip(),
        path=raw_path,
        backup_ok=backup_ok,
        expires_at=exp,
        nonce=nonce.strip(),
    )


async def maybe_attach_live_download_ticket(
    response_payload: dict[str, str | None],
    *,
    user_id: str,
    workspace_id: str,
    path: str,
    backup_ok: bool,
    sandbox: Any,
    canonical: str,
    work_dir: str,
) -> dict[str, str | None]:
    """Attach ``dl_token`` for running-workspace files ``> 8 MiB`` when ``url`` is None."""
    if response_payload.get("url") is not None:
        return response_payload

    try:
        sliced = await read_contained_sandbox_ranges(
            sandbox, canonical, work_dir=work_dir, byte_ranges=[(0, 1)]
        )
    except Exception as exc:
        logger.debug(
            "Skipping download ticket for live %s in %s: could not stat size (%s)",
            path,
            workspace_id,
            exc,
        )
        return response_payload

    if sliced is None or sliced.size <= DOWNLOAD_TICKET_MIN_BYTES:
        return response_payload

    token = issue_download_ticket(
        user_id=user_id,
        workspace_id=workspace_id,
        path=path,
        backup_ok=backup_ok,
    )
    if not token:
        return response_payload
    return {**response_payload, "dl_token": token}


async def maybe_attach_backup_download_ticket(
    response_payload: dict[str, str | None],
    *,
    user_id: str,
    workspace_id: str,
    path: str,
    normalized_path: str,
    backup_ok: bool,
) -> dict[str, str | None]:
    """Attach ``dl_token`` for backup/stopped-workspace files ``> 8 MiB`` when ``url`` is None."""
    if response_payload.get("url") is not None or not normalized_path:
        return response_payload

    try:
        locator = await get_file_locator(workspace_id, normalized_path)
    except Exception as exc:
        logger.debug(
            "Skipping download ticket for backup %s in %s: locator read failed (%s)",
            path,
            workspace_id,
            exc,
        )
        return response_payload

    file_size = locator.get("file_size") if isinstance(locator, dict) else None
    if not isinstance(file_size, int) or file_size <= DOWNLOAD_TICKET_MIN_BYTES:
        return response_payload

    token = issue_download_ticket(
        user_id=user_id,
        workspace_id=workspace_id,
        path=path,
        backup_ok=backup_ok,
    )
    if not token:
        return response_payload
    return {**response_payload, "dl_token": token}


def issue_drive_download_ticket(
    *, user_id: str, space: str, entry_id: str, seq: int, size: int, now: int | None = None
) -> str | None:
    """Mint a 60-second ticket for one version of a Drive file ``> 8 MiB``, else ``None``."""
    hmac_key = _derive_ticket_hmac_key()
    if hmac_key is None or size <= DOWNLOAD_TICKET_MIN_BYTES:
        return None
    issued_at = int(time.time()) if now is None else int(now)
    payload = {
        "uid": user_id,
        "space": space,
        "id": entry_id,
        "seq": seq,
        "exp": issued_at + DOWNLOAD_TICKET_TTL_SECONDS,
    }
    return signed_ticket.sign(payload, key=hmac_key, purpose=DRIVE_DOWNLOAD_TICKET_TYP)


def with_drive_download_ticket(
    link: dict[str, Any], *, principal: Any, space: str, entry_id: str, seq: int
) -> dict[str, Any]:
    """``link`` with a ``dl_token`` when a signed-in browser must fetch a large
    file through the server. A computer's or an app's token never gets one."""
    if link["signed"] or principal.auth != "session":
        return link
    token = issue_drive_download_ticket(
        user_id=principal.user_id, space=space, entry_id=entry_id, seq=seq, size=link["size"]
    )
    return {**link, "dl_token": token} if token else link


def verify_drive_download_ticket(token: str, *, now: int | None = None) -> dict[str, Any]:
    """The claims of a Drive ticket; 401 when it is forged, expired or for another use."""
    return _verified_payload(token, purpose=DRIVE_DOWNLOAD_TICKET_TYP, now=now)
