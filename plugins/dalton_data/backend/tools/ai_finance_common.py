"""Shared helpers for the AI-finance backend tool modules."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping

import httpx

from scripts.dalton.ai_finance_common import _canonical_uuid, _iso_date

_TOKEN = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_MAX_HOST_RESPONSE_BYTES_128K = 128 * 1024


def _canonical_identity(identity: Mapping[str, str]) -> dict[str, str] | None:
    cleaned: dict[str, str] = {}
    for key in (
        "user_id",
        "workspace_id",
        "thread_id",
        "run_id",
        "turn_origin_automation_id",
        "automation_execution_id",
    ):
        value = _canonical_uuid(identity.get(key))
        if value is None:
            return None
        cleaned[key] = value
    return cleaned


def _token(value: object) -> str | None:
    if isinstance(value, str) and _TOKEN.fullmatch(value):
        return value
    return None


def _pathlike(value: str) -> bool:
    folded = value.lower()
    if value.startswith(("/", "~", "\\")) or "\\" in value or "file:" in folded:
        return True
    return any(
        needle in folded
        for needle in ("/users/", "/home/", "/var/", "/tmp/", "/private/", "/opt/")
    )


async def _read_capped_128k(resp: httpx.Response) -> bytes | None:
    declared = resp.headers.get("content-length")
    if declared is not None:
        try:
            size = int(declared)
        except ValueError:
            return None
        if size < 0 or size > _MAX_HOST_RESPONSE_BYTES_128K:
            return None
    buf = bytearray()
    async for chunk in resp.aiter_bytes():
        if not chunk:
            continue
        if len(buf) + len(chunk) > _MAX_HOST_RESPONSE_BYTES_128K:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _refuse(code: str, error: str) -> str:
    return json.dumps({"ok": False, "code": code, "error": error}, ensure_ascii=False)


__all__ = [
    "_TOKEN",
    "_canonical_identity",
    "_canonical_uuid",
    "_iso_date",
    "_pathlike",
    "_read_capped_128k",
    "_refuse",
    "_token",
]
