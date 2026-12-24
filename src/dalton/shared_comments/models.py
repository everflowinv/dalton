"""Request and response models for shared file comments, reusing upstream schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.server.app.artifacts.models import (
    CommentAnchor,
    CommentMessageResponse,
    CommentResponse,
    CommentText,
    _whole_pairs,
)
from src.server.database.artifacts.records import RecordKind


class CreateSharedFileCommentRequest(BaseModel):
    """Create a comment on a shared file's published entry document.

    Forbids extra fields so top-level ``pictures`` are rejected.
    """

    model_config = ConfigDict(extra="forbid")

    anchor: CommentAnchor
    body: CommentText
    title: str | None = Field(default=None, max_length=2000)
    request_key: UUID | None = None
    ask_agent: bool = False
    model_name: str | None = None
    reasoning_effort: str | None = None

    @field_validator("title", mode="before")
    @classmethod
    def _storable_title(cls, value: Any) -> Any:
        return _whole_pairs(value)

    @model_validator(mode="after")
    def _reject_chart_and_pictures(self) -> CreateSharedFileCommentRequest:
        if self.anchor.kind == "chart":
            raise ValueError("a shared file takes no chart anchor")
        for box in self.anchor.boxes or ():
            if box.picture is not None:
                raise ValueError("shared file comments do not support pictures")
        return self


class AddSharedFileCommentMessageRequest(BaseModel):
    """Reply to an existing shared file comment (reopens if resolved)."""

    model_config = ConfigDict(extra="forbid")

    body: CommentText
    request_key: UUID | None = None
    ask_agent: bool = False
    model_name: str | None = None
    reasoning_effort: str | None = None


class EditSharedFileCommentMessageRequest(BaseModel):
    """Edit the caller's latest user message on an open comment."""

    model_config = ConfigDict(extra="forbid")

    body: CommentText


class UpdateSharedFileCommentRequest(BaseModel):
    """Resolve or reopen a shared file comment."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["open", "resolved"]


class SharedFileCommentMessageResponse(CommentMessageResponse):
    """A message inside a shared file comment thread.

    Matches upstream ``CommentMessageResponse``; ``written_by`` is always set on
    user messages so ``written_by_name`` (including ``None`` after member purge)
    is preserved on the wire.
    """


class SharedFileCommentResponse(CommentResponse):
    """A shared file comment shaped for upstream ``ArtifactComment`` consumers."""

    kind: RecordKind = "file"
    delivery: Literal["note", "queued", "sent"] = "note"
    thread_id: str | None = None
    thread_title: str | None = None
    thread_archived: bool = False
    resolved_at: datetime | None = None
    read_through: int = 0
    unread: int = 0
    messages: list[SharedFileCommentMessageResponse]
    version_seq: int
    created_by_name: str | None = None
    can_edit_message_id: str | None = None
    can_resolve: bool = False
    can_delete: bool = False
    agent_working: bool = False


class SharedFileCommentListResponse(BaseModel):
    comments: list[SharedFileCommentResponse]
    can_ask_agent: bool = False
    claude_code_available: bool = False
