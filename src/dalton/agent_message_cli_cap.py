"""Dalton guards on agent-to-agent messages: the pair loop limit for
``la threads send`` turns, and the delivery-time channel-binding recheck.

Reuses upstream ``agent_messages`` counter (``PAIR_LIMIT``, ``_count_pair``,
``_uncount``, ``_canonical``) and ``loop_limit`` wording so ``la threads send``
and ``message_agent`` share one counter between any two threads.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import HTTPException

from src.server.services import agent_messages as svc

logger = logging.getLogger(__name__)


async def enforce_cli_pair_limit(
    origin: Any,
    target_thread_id: str | None,
) -> None:
    """Count a CLI-originated send against the pair limit; raise 429 if over."""
    if origin is None or not target_thread_id:
        return
    if (
        getattr(origin, "type", None) != "agent"
        or getattr(origin, "agent", None) != "cli"
        or not getattr(origin, "id", None)
    ):
        return
    sender_id = svc._canonical(origin.id)
    target_id = svc._canonical(target_thread_id)
    if sender_id == target_id:
        return
    key, count = await svc._count_pair(sender_id, target_id)
    if count > svc.PAIR_LIMIT:
        await svc._uncount(key)
        from src.tools.agent_messages.tool import _NOT_SENT

        message = _NOT_SENT["loop_limit"].format(n=svc.PAIR_LIMIT)
        logger.info(
            "[AGENT_MESSAGE] CLI send %s -> %s refused at pair limit (%s)",
            sender_id,
            target_id,
            svc.PAIR_LIMIT,
        )
        raise HTTPException(
            status_code=429,
            detail={
                "message": message,
                "type": "loop_limit",
                "limit": svc.PAIR_LIMIT,
            },
        )


async def channel_bound_refusal(job: Any) -> Any:
    """Refuse delivery when the receiving thread was bound to an outside chat
    app after the message was queued; ``None`` lets delivery go on."""
    from src.dalton.automations.stop_notice_guard import is_channel_bound
    from src.server.services.report_back.notify_turn import NotOwed

    if await is_channel_bound(str(job.get("conversation_thread_id") or "")):
        return NotOwed("its thread is connected to an outside chat app")
    return None
