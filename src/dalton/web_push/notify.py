"""The ``dalton_web_push`` outbox executor: send settled news via Web Push.

Mirrors ``src/server/services/push/notify.py``: checks subscriptions first,
re-checks user validity (standing, removal ledger, team roster), consults
``settle_news``, re-verifies each subscription's owner before sending, limits
per-job concurrency to 4, enforces a batch send deadline inside the outbox
lease, immediately records every sent subscription ID onto the job payload, and
conditionally prunes 404/410 subscriptions by ``updated_at``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import time
from collections.abc import Mapping
from enum import Enum
from typing import Any

from src.config.product import get_product
from src.dalton.access_tiers import check_team_member_status_live
from src.dalton.services.member_removal_state import is_user_access_revoked
from src.dalton.settings import get_brand_name
from src.dalton.web_push import DALTON_WEB_PUSH_HOOK
from src.dalton.web_push import db as web_push_db
from src.dalton.web_push.vapid import VapidCredentials, get_vapid_credentials
from src.server.database.runs import outbox as outbox_db
from src.server.services.account import read_standing
from src.server.services.notices import settle_job_ids, settle_news

logger = logging.getLogger(__name__)

#: Payload key listing subscription IDs a retried job already reached.
_SENT_KEY = "sent_subscription_ids"
#: Batch start deadline well inside the outbox's 60 s lease.
SEND_SECONDS = 20.0
#: Per-request HTTP timeout.
REQUEST_TIMEOUT_SECONDS = 5.0
#: Maximum concurrent HTTP sends inside a single job.
MAX_CONCURRENT_SENDS = 4
#: TTL values in seconds (RFC 8030 requires a positive integer).
TTL_WAKEUP_SECONDS = 3600
TTL_DEFAULT_SECONDS = 86400

_TOPIC_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class WebPushOutcome(str, Enum):
    SENT = "sent"
    GONE = "gone"
    RETRY = "retry"
    DROP = "drop"


class WebPushRetry(Exception):
    """A push service or network error occurred; the outbox retries the job."""


def _topic_for(collapse_id: str) -> str:
    """Build an RFC 8030 ``Topic`` header value (base64url chars, max 32)."""
    compact = collapse_id.replace("-", "")
    if _TOPIC_SAFE_RE.match(compact):
        return compact
    digest = hashlib.sha256(collapse_id.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")[:32]


def _resolve_title(raw_title: str) -> str:
    """Replace the upstream default product name with the deployment's brand name."""
    if raw_title == get_product().name:
        return get_brand_name()
    return raw_title


def _classify_status(status_code: int) -> WebPushOutcome:
    if 200 <= status_code < 300:
        return WebPushOutcome.SENT
    if status_code in (404, 410):
        return WebPushOutcome.GONE
    if status_code == 429 or 500 <= status_code < 600:
        return WebPushOutcome.RETRY
    return WebPushOutcome.DROP


def _send_one_sync(
    *,
    subscription: Mapping[str, Any],
    data: str,
    vapid: VapidCredentials,
    ttl: int,
    topic: str,
    timeout: float,
) -> tuple[WebPushOutcome, int | None]:
    """Blocking single-subscription send executed via ``asyncio.to_thread``."""
    import requests
    from pywebpush import WebPushException, webpush

    class _NoRedirectSession(requests.Session):
        def resolve_redirects(self, resp, req, **kwargs):
            return iter(())

    subscription_info = {
        "endpoint": subscription["endpoint"],
        "keys": {
            "p256dh": subscription["p256dh"],
            "auth": subscription["auth"],
        },
    }
    session = _NoRedirectSession()
    try:
        response = webpush(
            subscription_info=subscription_info,
            data=data,
            vapid_private_key=vapid.private_key,
            vapid_claims={"sub": vapid.subject},
            ttl=ttl,
            headers={"Topic": topic},
            timeout=timeout,
            requests_session=session,
        )
    except WebPushException as exc:
        resp = getattr(exc, "response", None)
        status = getattr(resp, "status_code", None)
        if isinstance(status, int):
            return _classify_status(status), status
        return WebPushOutcome.RETRY, None
    except (requests.RequestException, OSError):
        return WebPushOutcome.RETRY, None
    finally:
        session.close()

    status = getattr(response, "status_code", 201)
    if not isinstance(status, int):
        return WebPushOutcome.SENT, None
    return _classify_status(status), status


async def _record_sent(job: Mapping[str, Any], sub_id: str) -> None:
    """Renew lease and immediately persist ``sub_id`` on the job payload."""
    job_id = job.get("hook_outbox_id")
    if not job_id:
        return
    if job.get("attempts") is not None:
        from src.server.ports.outbox import LEASE_SECONDS

        await outbox_db.extend_job_lease(
            str(job_id), LEASE_SECONDS, attempts=job["attempts"]
        )
    await outbox_db.add_to_job_payload_list(str(job_id), _SENT_KEY, [sub_id])


async def _deliver(
    *,
    job: Mapping[str, Any],
    user_id: str,
    subscription: Mapping[str, Any],
    data: str,
    vapid: VapidCredentials,
    ttl: int,
    topic: str,
    deadline: float,
    semaphore: asyncio.Semaphore,
) -> WebPushOutcome:
    sub_id = str(subscription["id"])
    async with semaphore:
        remaining = deadline - time.time()
        if remaining <= 0:
            return WebPushOutcome.RETRY
        owner = await web_push_db.get_subscription_owner(subscription["endpoint"])
        if owner != user_id:
            logger.info("[WEB_PUSH] skipped subscription %s: owner changed or deleted", sub_id)
            return WebPushOutcome.DROP
        remaining = deadline - time.time()
        if remaining <= 0:
            return WebPushOutcome.RETRY
        timeout = min(REQUEST_TIMEOUT_SECONDS, remaining)
        outcome, status = await asyncio.to_thread(
            _send_one_sync,
            subscription=subscription,
            data=data,
            vapid=vapid,
            ttl=ttl,
            topic=topic,
            timeout=timeout,
        )
        if outcome is WebPushOutcome.SENT:
            await _record_sent(job, sub_id)
        elif outcome is WebPushOutcome.GONE:
            await web_push_db.delete_subscription_if_unchanged(
                subscription["endpoint"], subscription["updated_at"]
            )
            logger.info("[WEB_PUSH] pruned subscription %s (status=%s)", sub_id, status)
        elif outcome is WebPushOutcome.DROP:
            logger.warning(
                "[WEB_PUSH] non-retryable response for subscription %s (status=%s)",
                sub_id,
                status,
            )
        return outcome


async def _user_is_active(user_id: str) -> bool:
    """Return True if the user is active and not revoked or removed.

    Raises :class:`WebPushRetry` when standing, removal ledger, or team
    membership cannot be verified.
    """
    standing = await read_standing(user_id, unknown_on_cache_error=True)
    if standing.suspended:
        return False
    if standing.account is None:
        raise WebPushRetry("Unable to verify account standing")
    try:
        if await is_user_access_revoked(user_id, bypass_cache=True):
            return False
    except Exception as exc:
        raise WebPushRetry("Unable to verify member removal ledger") from exc
    member_status = await check_team_member_status_live(user_id)
    if member_status == "removed":
        return False
    if member_status == "lookup_error":
        raise WebPushRetry("Unable to verify team membership status")
    return True


async def execute_web_push(job: dict[str, Any]) -> None:
    """Execute one ``dalton_web_push`` outbox job."""
    deadline = time.time() + SEND_SECONDS
    ids = settle_job_ids(job)
    if ids is None:
        return
    user_id, thread_id, _run_id = ids
    payload = job.get("payload") or {}

    subscriptions = await web_push_db.list_subscriptions(user_id)
    if not subscriptions:
        return

    already_sent = set(payload.get(_SENT_KEY) or ())
    targets = [s for s in subscriptions if str(s["id"]) not in already_sent]
    if not targets:
        return

    if not await _user_is_active(user_id):
        return

    news = await settle_news(payload)
    if news is None:
        return

    message = news.notice
    collapse_id = str(payload.get("wakeup_id") or thread_id)
    ttl = TTL_WAKEUP_SECONDS if news.origin == "wakeup" else TTL_DEFAULT_SECONDS
    topic = _topic_for(collapse_id)
    body_json = json.dumps(
        {
            "title": _resolve_title(message.title),
            "body": message.body,
            "tag": collapse_id,
            "url": f"/chat/t/{thread_id}",
        },
        ensure_ascii=False,
    )
    vapid = await get_vapid_credentials()
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_SENDS)

    outcomes = await asyncio.gather(
        *(
            _deliver(
                job=job,
                user_id=user_id,
                subscription=sub,
                data=body_json,
                vapid=vapid,
                ttl=ttl,
                topic=topic,
                deadline=deadline,
                semaphore=semaphore,
            )
            for sub in targets
        ),
        return_exceptions=True,
    )
    failed = 0
    for outcome in outcomes:
        if isinstance(outcome, Exception):
            logger.warning(
                "[WEB_PUSH] subscription send failed: %s", type(outcome).__name__
            )
        if outcome is WebPushOutcome.RETRY or isinstance(outcome, Exception):
            failed += 1
    if failed:
        raise WebPushRetry(f"{failed} subscription(s) of {len(targets)} to retry")


def register_outbox_executors() -> None:
    """Bind the ``dalton_web_push`` executor before the drainer starts."""
    from src.server.ports.outbox import register_hook_executor

    register_hook_executor(DALTON_WEB_PUSH_HOOK, execute_web_push)
