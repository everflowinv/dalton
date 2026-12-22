"""Authenticated Web Push endpoints (``/api/v1/dalton/web-push``)."""

from __future__ import annotations

import logging
from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from src.dalton.web_push import db as web_push_db
from src.dalton.web_push.validation import validate_endpoint, validate_subscription_keys
from src.dalton.web_push.vapid import get_vapid_credentials
from src.server.utils.api import AnyStateUserId, CurrentUserId, handle_api_exceptions

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/dalton/web-push", tags=["Dalton Web Push"])


class VapidPublicKeyResponse(BaseModel):
    public_key: str


class WebPushSubscriptionKeys(BaseModel):
    p256dh: str = Field(min_length=1, max_length=256)
    auth: str = Field(min_length=1, max_length=128)


class WebPushSubscribeRequest(BaseModel):
    endpoint: str = Field(min_length=1, max_length=2048)
    keys: WebPushSubscriptionKeys


class WebPushUnsubscribeRequest(BaseModel):
    endpoint: str = Field(min_length=1, max_length=2048)


class WebPushSubscriptionResponse(BaseModel):
    id: UUID
    endpoint: str
    created_at: datetime
    updated_at: datetime


@router.get("/vapid-public-key", response_model=VapidPublicKeyResponse)
@handle_api_exceptions("get web push vapid public key", logger)
async def get_web_push_vapid_public_key_endpoint(
    user_id: CurrentUserId,  # noqa: ARG001
) -> VapidPublicKeyResponse:
    creds = await get_vapid_credentials()
    return VapidPublicKeyResponse(public_key=creds.public_key)


@router.post("/subscriptions", response_model=WebPushSubscriptionResponse)
@handle_api_exceptions("upsert web push subscription", logger)
async def upsert_web_push_subscription_endpoint(
    body: WebPushSubscribeRequest,
    user_id: CurrentUserId,
) -> WebPushSubscriptionResponse:
    try:
        endpoint = validate_endpoint(body.endpoint)
        p256dh, auth = validate_subscription_keys(body.keys.p256dh, body.keys.auth)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    row = await web_push_db.upsert_subscription(
        user_id=user_id,
        endpoint=endpoint,
        p256dh=p256dh,
        auth=auth,
    )
    return WebPushSubscriptionResponse(
        id=row["id"],
        endpoint=row["endpoint"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


@router.delete("/subscriptions", status_code=204)
@handle_api_exceptions("delete web push subscription", logger)
async def delete_web_push_subscription_endpoint(
    body: WebPushUnsubscribeRequest,
    user_id: AnyStateUserId,
) -> Response:
    """Open to suspended accounts so signing out always cleans up the device."""
    endpoint = body.endpoint.strip()
    if endpoint:
        await web_push_db.delete_subscription(user_id, endpoint)
    return Response(status_code=204)
