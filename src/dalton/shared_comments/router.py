"""FastAPI router for shared file comments (``/api/v1/dalton/shared-files/{artifact_id}/comments``)."""

from __future__ import annotations

import logging

from fastapi import APIRouter
from fastapi.responses import Response

from src.dalton.shared_comments import service
from src.dalton.shared_comments.models import (
    AddSharedFileCommentMessageRequest,
    CreateSharedFileCommentRequest,
    EditSharedFileCommentMessageRequest,
    SharedFileCommentListResponse,
    SharedFileCommentResponse,
    UpdateSharedFileCommentRequest,
)
from src.server.utils.api import CurrentUserId, handle_api_exceptions

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/dalton/shared-files/{artifact_id}/comments",
    tags=["Dalton Shared File Comments"],
)


@router.get("", response_model=SharedFileCommentListResponse)
@handle_api_exceptions("list shared file comments", logger)
async def list_shared_file_comments_endpoint(
    artifact_id: str,
    user_id: CurrentUserId,
) -> SharedFileCommentListResponse:
    return await service.list_shared_file_comments(artifact_id, caller_id=user_id)


@router.post("", response_model=SharedFileCommentResponse, status_code=201)
@handle_api_exceptions("create shared file comment", logger)
async def create_shared_file_comment_endpoint(
    artifact_id: str,
    body: CreateSharedFileCommentRequest,
    user_id: CurrentUserId,
) -> SharedFileCommentResponse:
    return await service.create_shared_file_comment(
        artifact_id, body, caller_id=user_id
    )


@router.post(
    "/{comment_id}/messages",
    response_model=SharedFileCommentResponse,
    status_code=201,
)
@handle_api_exceptions("add shared file comment message", logger)
async def add_shared_file_comment_message_endpoint(
    artifact_id: str,
    comment_id: str,
    body: AddSharedFileCommentMessageRequest,
    user_id: CurrentUserId,
) -> SharedFileCommentResponse:
    return await service.add_shared_file_comment_message(
        artifact_id, comment_id, body, caller_id=user_id
    )


@router.patch(
    "/{comment_id}/messages/{message_id}",
    response_model=SharedFileCommentResponse,
)
@handle_api_exceptions("edit shared file comment message", logger)
async def edit_shared_file_comment_message_endpoint(
    artifact_id: str,
    comment_id: str,
    message_id: str,
    body: EditSharedFileCommentMessageRequest,
    user_id: CurrentUserId,
) -> SharedFileCommentResponse:
    return await service.edit_shared_file_comment_message(
        artifact_id, comment_id, message_id, body, caller_id=user_id
    )


@router.patch("/{comment_id}", response_model=SharedFileCommentResponse)
@handle_api_exceptions("update shared file comment", logger)
async def update_shared_file_comment_endpoint(
    artifact_id: str,
    comment_id: str,
    body: UpdateSharedFileCommentRequest,
    user_id: CurrentUserId,
) -> SharedFileCommentResponse:
    return await service.update_shared_file_comment(
        artifact_id, comment_id, body, caller_id=user_id
    )


@router.delete("/{comment_id}", status_code=204)
@handle_api_exceptions("delete shared file comment", logger)
async def delete_shared_file_comment_endpoint(
    artifact_id: str,
    comment_id: str,
    user_id: CurrentUserId,
) -> Response:
    await service.delete_shared_file_comment(
        artifact_id, comment_id, caller_id=user_id
    )
    return Response(status_code=204)
