"""Forward a settled web chat reply to the caller's bound channel DM."""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx
from fastapi import HTTPException

from src.dalton.capabilities import require_channel_platform_capability
from src.dalton.channels.deliverable_text import extract_deliverable_text_from_messages
from src.dalton.colleague_outbound_guard import is_run_row_outbound_blocked
from src.dalton.company_identity import reject_company_system_auth
from src.dalton.database.channel_gateway import (
    FORWARD_DELIVERY_KEY_PREFIX,
    SUPPORTED_PLATFORMS,
    get_user_channel_apps,
    is_proactive_target_allowed_in_settings,
)
from src.dalton.database.runs import get_settled_attempt_for_response
from src.dalton.notify.channel_transport import GATEWAY_DELIVERY_READ_TIMEOUT_S
from src.dalton.services.personal_integration_guard import (
    check_personal_thread_send_allowed,
)
from src.server.database.conversation.threads_read import get_thread_auth_meta
from src.server.services.history.reader import CheckpointHistoryReader
from src.server.services.runs.finalization import settled_run
from src.server.services.shared_workspaces.access import thread_access
from src.tools.messaging.tools import GatewayError, gateway_call

logger = logging.getLogger(__name__)

_SEND_TIMEOUT = httpx.Timeout(GATEWAY_DELIVERY_READ_TIMEOUT_S, connect=5.0)
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_IMG_TAG_RE = re.compile(r"<img", re.IGNORECASE)
_IMAGE_BANG_RE = re.compile(r"(?<!\\)((?:\\\\)*)!\[")


def forward_delivery_key(user_id: str, request_id: str) -> str:
    """Build the Scenario C delivery/idempotency key for a manual reply forward."""
    return f"{FORWARD_DELIVERY_KEY_PREFIX}{user_id}:{request_id}"


def _is_closing_fence(line: str, fence_char: str, fence_len: int) -> bool:
    stripped = line.rstrip("\r\n")
    leading_spaces = len(stripped) - len(stripped.lstrip(" "))
    if leading_spaces > 3:
        return False
    rest = stripped[leading_spaces:]
    count = 0
    while count < len(rest) and rest[count] == fence_char:
        count += 1
    if count < fence_len:
        return False
    return rest[count:].strip(" \t") == ""


def _defuse_non_code_text(text: str) -> str:
    out = _IMAGE_BANG_RE.sub(r"\1\\![", text)
    return _IMG_TAG_RE.sub("&lt;img", out)


def defuse_images(text: str) -> str:
    """Disable Markdown and HTML image syntax outside fenced code blocks."""
    if not text:
        return text
    out: list[str] = []
    plain_lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0

    for line in text.splitlines(keepends=True):
        if fence_char is not None:
            out.append(line)
            if _is_closing_fence(line, fence_char, fence_len):
                fence_char = None
                fence_len = 0
            continue
        match = _FENCE_OPEN_RE.match(line.rstrip("\r\n"))
        if match:
            marker, info = match.group(1), match.group(2)
            # CommonMark: backtick fence info strings cannot contain backticks.
            if marker[0] == "~" or "`" not in info:
                if plain_lines:
                    out.append(_defuse_non_code_text("".join(plain_lines)))
                    plain_lines.clear()
                fence_char = marker[0]
                fence_len = len(marker)
                out.append(line)
                continue
        plain_lines.append(line)

    if plain_lines:
        out.append(_defuse_non_code_text("".join(plain_lines)))
    return "".join(out)


async def forward_reply_to_dm(
    *,
    user_id: str,
    thread_id: str,
    response_id: str,
    platform: str,
    request_id: str,
    fresh_eyes_id: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Validate, extract, defuse images, and forward a settled reply to ``<platform>:@me``."""
    cleaned_platform = str(platform or "").strip().lower()
    if cleaned_platform not in SUPPORTED_PLATFORMS:
        raise HTTPException(
            status_code=400, detail=f"Unsupported platform: {platform!r}"
        )

    # 1. Capability and identity checks.
    require_channel_platform_capability(cleaned_platform)
    reject_company_system_auth(user_id)

    # 2. Thread access check and workspace resolution.
    meta = await get_thread_auth_meta(thread_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    await thread_access(thread_id, user_id, meta=meta)
    workspace_id = str(meta["workspace_id"]) if meta.get("workspace_id") else None

    # 3. Verify response_id is still the displayed settled attempt on thread_id.
    row = await get_settled_attempt_for_response(thread_id, response_id)
    if row is None:
        return 409, {"status": "failed", "code": "reply_replaced"}

    target = f"{cleaned_platform}:@me"

    # 4. Outbound guards against the selected attempt row.
    if is_run_row_outbound_blocked(row):
        return 403, {"status": "failed", "code": "colleague_outbound_blocked"}
    personal_ok, _ = await check_personal_thread_send_allowed(
        thread_id=thread_id,
        caller_user_id=user_id,
        run_id=response_id,
        target=target,
    )
    if not personal_ok:
        return 403, {"status": "failed", "code": "personal_integration_outbound_blocked"}

    # 5. Extract deliverable text (fresh-eyes row or main-turn checkpoint).
    if fresh_eyes_id:
        from src.dalton.fresh_eyes.store import get_run as get_fresh_eyes_run

        fe_row = await get_fresh_eyes_run(fresh_eyes_id)
        if (
            fe_row is None
            or str(fe_row.get("parent_thread_id") or "") != str(thread_id)
            or str(fe_row.get("parent_response_id") or "") != str(response_id)
        ):
            return 404, {"status": "failed", "code": "fresh_eyes_not_found"}
        if fe_row.get("status") != "completed":
            return 409, {"status": "failed", "code": "fresh_eyes_not_completed"}
        raw_text = str(fe_row.get("reply_text") or "")
    else:
        try:
            turn = await CheckpointHistoryReader.get_instance().aget_run_turn(
                thread_id, response_id
            )
        except Exception:
            logger.warning(
                "[forward_reply] failed to read turn for thread=%s response=%s",
                thread_id,
                response_id,
                exc_info=True,
            )
            return 503, {"status": "failed", "code": "reply_unavailable"}
        if turn is None:
            return 409, {"status": "failed", "code": "reply_replaced"}

        settled = await settled_run(response_id)
        if settled.posted_nothing:
            return 409, {"status": "failed", "code": "nothing_to_forward"}

        raw_text = extract_deliverable_text_from_messages(turn.messages).text
    text = defuse_images(raw_text)
    if not text.strip():
        return 409, {"status": "failed", "code": "nothing_to_forward"}

    # 6. Check proactive agent_messages settings (per §10 item 3).
    apps_cfg = await get_user_channel_apps(user_id)
    proactive_ok, _ = is_proactive_target_allowed_in_settings(
        apps_cfg, cleaned_platform, target
    )
    if not proactive_ok:
        platform_cfg = apps_cfg.get(cleaned_platform) if apps_cfg is not None else None
        if isinstance(platform_cfg, dict):
            agent_msgs = platform_cfg.get("agent_messages") or {}
            if not bool(agent_msgs.get("enabled")):
                return 403, {"status": "failed", "code": "agent_messages_off"}
            return 403, {"status": "failed", "code": "dm_not_allowed"}
        # Platform entry absent (e.g. just unbound): defer to I-6 binding check.

    # 7. Re-verify thread access immediately before submitting to the gateway.
    await thread_access(thread_id, user_id)

    # 8. Submit to the gateway /agent/send endpoint.
    try:
        resp = await gateway_call(
            "POST",
            "/agent/send",
            user_id=user_id,
            timeout=_SEND_TIMEOUT,
            body={
                "thread_id": thread_id,
                "run_id": response_id,
                "workspace_id": workspace_id,
                "target": target,
                "text": text,
                "files": [],
                "idempotency_key": forward_delivery_key(user_id, request_id),
            },
        )
    except GatewayError as exc:
        return 200, {
            "status": "unknown" if exc.delivered_unknown else "failed",
            "code": None,
        }
    return 200, {
        "status": resp.get("status") or "unknown",
        "code": resp.get("code"),
    }
