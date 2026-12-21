"""Shared helpers for Dalton MCP gateway tool modules.

Centralizes URL builders, origin stamping, client prefix lookup, UUID5
idempotency helpers, and in-process ASGI thread message dispatch so
``agent_tools.py`` and ``agent_tools_more.py`` share one implementation.

Core-universal module (zero deployment-proprietary or single-vendor identifiers).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import quote
from uuid import UUID, uuid4, uuid5

import httpx

from src.dalton.mcp_gateway.guards import _release_redis_lock
from src.dalton.mcp_gateway.oauth import _db_get_grant, get_mcp_public_base_url
from src.dalton.settings import get_dalton_public_app_url, get_internal_service_token
from src.server.dependencies.principal import Principal
from src.utils.cache.redis_cache import get_cache_client

logger = logging.getLogger(__name__)

IDEM_TTL_SECONDS: int = 600
IDEM_WAIT_SECONDS: float = 2.0
IDEM_POLL_INTERVAL_SECONDS: float = 0.1
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def public_base_url() -> str:
    base = get_mcp_public_base_url()
    if base:
        return base.rstrip("/")
    return get_dalton_public_app_url().strip().rstrip("/")


def dalton_url(path: str) -> str:
    base = public_base_url()
    clean_path = path if path.startswith("/") else f"/{path}"
    return f"{base}{clean_path}" if base else clean_path


def workspace_url(workspace_id: str) -> str:
    return dalton_url(f"/chat?workspace={quote(str(workspace_id), safe='')}")


def thread_url(thread_id: str) -> str:
    return dalton_url(f"/chat/{quote(str(thread_id), safe='')}")


def iso_str(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    return str(val)


def to_float(val: Any) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, Decimal):
        return float(val)
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def is_valid_uuid(value: str | None) -> bool:
    if not value:
        return False
    try:
        UUID(str(value).strip())
        return True
    except (ValueError, TypeError):
        return False


def stamp_origin(
    principal: Principal,
    *,
    grant_id: str | None = None,
    client_name: str | None = None,
) -> dict[str, Any]:
    """Build thread metadata recording OAuth/PAT provenance (``origin_auth`` & ``client_id``)."""
    meta: dict[str, Any] = {
        "origin_auth": principal.auth,
        "client_id": principal.client_id,
        "origin_client_id": principal.client_id,
    }
    if grant_id:
        meta["grant_id"] = grant_id
    if client_name:
        meta["client_name"] = client_name
    return meta


async def resolve_client_prefix(grant_id: str | None) -> str:
    """Resolve client display name from the OAuth grant record, falling back to ``MCP``."""
    if not grant_id:
        return "MCP"
    try:
        grant = await _db_get_grant(grant_id)
    except Exception as exc:
        logger.debug("Failed to look up grant client_name for grant_id=%s: %s", grant_id, exc)
        return "MCP"
    if not isinstance(grant, dict):
        return "MCP"
    raw = str(grant.get("client_name") or "").strip()
    cleaned = _CONTROL_CHAR_RE.sub("", raw).strip()[:60]
    return cleaned or "MCP"


def compute_request_key_uuid5(
    *,
    namespace: UUID,
    user_id: str,
    tool_name: str,
    idempotency_key: str | None,
    implicit_parts: tuple[str, ...],
    bucket_seconds: int | None = None,
    thread_id: str | None = None,
) -> str:
    """Compute a deterministic UUID5 ``request_key`` accepted by ``ChatRequest``."""
    if idempotency_key and idempotency_key.strip():
        if thread_id:
            material = f"{user_id}:{tool_name}:follow_up:{thread_id}:{idempotency_key.strip()}"
        else:
            material = f"{user_id}:{tool_name}:explicit:{idempotency_key.strip()}"
    elif bucket_seconds is not None and bucket_seconds > 0:
        bucket = int(time.time() // bucket_seconds)
        joined = ":".join(implicit_parts)
        material = f"{user_id}:{tool_name}:implicit:{bucket}:{joined}"
    else:
        joined = ":".join(implicit_parts)
        material = f"{user_id}:{tool_name}:implicit:{joined}"
    return str(uuid5(namespace, material))


def get_idem_redis() -> Any | None:
    cache = get_cache_client()
    if (
        cache is None
        or not getattr(cache, "enabled", False)
        or getattr(cache, "client", None) is None
    ):
        return None
    return cache.client


async def idem_acquire(
    request_key: str,
    *,
    on_timeout: Literal["pending", "unavailable"] = "pending",
) -> tuple[str, dict[str, Any] | None, str | None]:
    """Try to acquire Redis idempotency lock for ``request_key``."""
    redis_client = get_idem_redis()
    if redis_client is None:
        return "unavailable", None, None

    idem_key = f"dalton:mcp:idem:{request_key}"
    lock_token = f"pending:{uuid4().hex}"
    try:
        acquired = await redis_client.set(
            idem_key, lock_token, nx=True, ex=IDEM_TTL_SECONDS
        )
        if acquired:
            return "acquired", None, lock_token

        deadline = time.monotonic() + IDEM_WAIT_SECONDS
        while True:
            raw = await redis_client.get(idem_key)
            if raw is None:
                reacquired = await redis_client.set(
                    idem_key, lock_token, nx=True, ex=IDEM_TTL_SECONDS
                )
                if reacquired:
                    return "acquired", None, lock_token
                if on_timeout == "unavailable":
                    return "unavailable", None, None
                if time.monotonic() >= deadline:
                    return "pending", None, None
                await asyncio.sleep(IDEM_POLL_INTERVAL_SECONDS)
                continue
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8", errors="replace")
            if isinstance(raw, str) and not raw.startswith("pending:"):
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return "hit", parsed, None
            if time.monotonic() >= deadline:
                return on_timeout, None, None
            await asyncio.sleep(IDEM_POLL_INTERVAL_SECONDS)
    except Exception as exc:
        logger.debug("MCP idempotency Redis check failed for key=%s: %s", request_key, exc)
        return "unavailable", None, None


async def idem_complete(
    request_key: str,
    payload: dict[str, Any],
    *,
    ttl_seconds: int = IDEM_TTL_SECONDS,
    extra_fields: dict[str, Any] | None = None,
) -> None:
    redis_client = get_idem_redis()
    if redis_client is None:
        return
    stored = dict(payload)
    if extra_fields:
        stored.update(extra_fields)
    try:
        await redis_client.setex(
            f"dalton:mcp:idem:{request_key}",
            max(1, int(ttl_seconds)),
            json.dumps(stored, ensure_ascii=False, separators=(",", ":")),
        )
    except Exception as exc:
        logger.debug("MCP idempotency Redis write failed for key=%s: %s", request_key, exc)


async def idem_release(request_key: str, lock_token: str | None) -> None:
    if not lock_token:
        return
    cache = get_cache_client()
    redis_client = get_idem_redis()
    if redis_client is None:
        return
    use_cache = cache if getattr(cache, "client", None) is redis_client else None
    await _release_redis_lock(
        redis_client,
        f"dalton:mcp:idem:{request_key}",
        lock_token,
        cache=use_cache,
    )


def get_asgi_app() -> Any:
    from src.server.app.setup import app

    return app


async def dispatch_thread_message_asgi(
    *,
    thread_id: str,
    workspace_id: str,
    user_id: str,
    prompt: str,
    request_key: str,
    turn_sender_token: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Dispatch a background turn via in-process ASGI POST ``/api/v1/threads/{id}/messages``.

    Passes ``turn_sender_token`` (``oauth`` or ``pat``) in the request body so
    the server-token request preserves token provenance and ``is_user_started_turn``
    evaluates to ``False`` for MCP turns.
    """
    service_token = get_internal_service_token()
    headers: dict[str, str] = {
        "X-Dispatch": "background",
        "X-User-Id": user_id,
    }
    if service_token:
        headers["X-Service-Token"] = service_token

    body: dict[str, Any] = {
        "messages": [{"role": "user", "content": prompt}],
        "workspace_id": workspace_id,
        "request_key": request_key,
    }
    if isinstance(turn_sender_token, str):
        cleaned_token = turn_sender_token.strip()
        if cleaned_token:
            body["turn_sender_token"] = cleaned_token

    transport = httpx.ASGITransport(app=get_asgi_app())
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://dalton.internal",
        timeout=httpx.Timeout(15.0),
    ) as client:
        resp = await client.post(
            f"/api/v1/threads/{thread_id}/messages",
            json=body,
            headers=headers,
        )
    try:
        data = resp.json()
    except Exception:
        data = {}
    return resp.status_code, data if isinstance(data, dict) else {}


__all__ = [
    "IDEM_POLL_INTERVAL_SECONDS",
    "IDEM_TTL_SECONDS",
    "IDEM_WAIT_SECONDS",
    "compute_request_key_uuid5",
    "dalton_url",
    "dispatch_thread_message_asgi",
    "get_asgi_app",
    "get_idem_redis",
    "idem_acquire",
    "idem_complete",
    "idem_release",
    "is_valid_uuid",
    "iso_str",
    "public_base_url",
    "resolve_client_prefix",
    "stamp_origin",
    "thread_url",
    "to_float",
    "workspace_url",
]
