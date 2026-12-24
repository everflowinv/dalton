"""Unit tests for Round 3: shared file comments backend, metadata, script injection, and purge."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
import pytest

import src.server.app.setup  # noqa: F401  (loads the app before the comment routes, as the server does)
from src.dalton.database import member_purge_sql as purge_sql
from src.dalton.monitors import db as monitor_db
from src.dalton.monitors import grants as monitor_grants
from src.dalton.monitors import service as monitor_service
from src.dalton.monitors import shared_documents as shared_doc_service
from src.dalton.monitors.models import MonitorRecord, SharedDocumentRecord
from src.dalton.shared_comments import db as comments_db
from src.dalton.shared_comments import service as comments_service
from src.dalton.shared_comments.db import (
    SharedCommentConflict,
    SharedCommentForbidden,
    SharedCommentNotFound,
    SharedFileComment,
    SharedFileCommentMessage,
)
from src.dalton.shared_comments.models import (
    AddSharedFileCommentMessageRequest,
    CreateSharedFileCommentRequest,
)
from src.dalton.shared_comments.router import router as comments_router
from src.server.app import public as public_app
from src.server.app import share_access
from src.server.database.artifacts import Artifact, Version
from src.server.database.artifacts.versions import StoredVersionFile
from src.server.database.share_links import KIND_FILE, ShareLink
from src.server.preview_proxy.page_bridge import bridge_for
from src.server.services import account as account_service
from src.server.services.share_audience import ORGANIZATION, PUBLIC
from src.server.utils.api import Viewer, get_current_user_id, get_viewer

NOW = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
ART_ID = "10000000-0000-4000-8000-000000000001"
OTHER_ART_ID = "10000000-0000-4000-8000-000000000002"
WS_ID = "20000000-0000-4000-8000-000000000001"
DOC_ID = "30000000-0000-4000-8000-000000000001"
MON_ID = "40000000-0000-4000-8000-000000000001"
CODE = "sharedcode01"
ENTRY_PATH = "dash/index.html"
SUB_PATH = "dash/sub.html"

OWNER = "owner-1"
ADMIN = "admin-1"
MEMBER = "member-1"
NON_MEMBER = "internal-2"
EXTERNAL = "external-1"
TIERS = {
    OWNER: "internal",
    ADMIN: "admin",
    MEMBER: "internal",
    NON_MEMBER: "internal",
    EXTERNAL: "external",
}
USER_NAMES = {
    OWNER: "Alice Owner",
    ADMIN: "Bob Admin",
    MEMBER: "Carol Member",
    NON_MEMBER: "Dan Internal",
    EXTERNAL: "Eve External",
}


def _make_doc(
    *,
    artifact_id: str = ART_ID,
    visibility: str = "members",
    published_seq: int = 2,
    entry_path: str = ENTRY_PATH,
    member_user_ids: tuple[str, ...] = (MEMBER,),
    acl_revision: int = 1,
    workspace_owner_user_id: str = OWNER,
) -> SharedDocumentRecord:
    return SharedDocumentRecord(
        doc_id=DOC_ID,
        artifact_id=artifact_id,
        owner_user_id=OWNER,
        title="Q4 Report",
        visibility=visibility,  # type: ignore[arg-type]
        published_seq=published_seq,
        keep_updated=False,
        acl_revision=acl_revision,
        created_at=NOW,
        updated_at=NOW,
        artifact_code=CODE,
        workspace_id=WS_ID,
        entry_path=entry_path,
        owner_name=USER_NAMES[OWNER],
        owner_email="owner@example.com",
        member_user_ids=member_user_ids,
        workspace_owner_user_id=workspace_owner_user_id,
    )


def _make_monitor(
    *,
    entry_path: str = ENTRY_PATH,
    visibility: str = "company",
    published_seq: int = 2,
) -> MonitorRecord:
    return MonitorRecord(
        monitor_id=MON_ID,
        slug="alpha-board",
        artifact_id=ART_ID,
        owner_user_id=OWNER,
        title="Alpha Board",
        category="us",
        sort_order=0,
        visibility=visibility,  # type: ignore[arg-type]
        published_seq=published_seq,
        keep_updated=False,
        source_kind="workspace",
        source_ref=f"{WS_ID}:{entry_path}",
        acl_revision=1,
        created_at=NOW,
        updated_at=NOW,
        artifact_code=CODE,
        workspace_id=WS_ID,
        entry_path=entry_path,
        owner_name=USER_NAMES[OWNER],
        owner_email="owner@example.com",
        last_verified_seq=published_seq,
    )


TEST_KEY = b"dalton-shared-comments-test-key!"


@pytest.fixture(autouse=True)
def _stub_grant_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.server.services import file_grants
    from src.server.services.artifacts import grants as artifact_grants

    monkeypatch.setattr(monitor_grants._MONITOR_CODEC, "_key", TEST_KEY)
    monkeypatch.setattr(monitor_grants._SHARED_DOC_CODEC, "_key", TEST_KEY)
    monkeypatch.setattr(artifact_grants._VISITOR, "_key", TEST_KEY)
    monkeypatch.setattr(artifact_grants._OWNER, "_key", TEST_KEY)
    monkeypatch.setattr(artifact_grants._MEMBER, "_key", TEST_KEY)
    monkeypatch.setattr(file_grants._CODEC, "_key", TEST_KEY)


def _make_link(
    *,
    artifact_id: str = ART_ID,
    shared: bool = False,
    entry_path: str = ENTRY_PATH,
) -> ShareLink:
    art = Artifact(
        artifact_id=artifact_id,
        code=CODE,
        workspace_id=WS_ID,
        kind="file",
        path=entry_path,
        created_thread_id=None,
        bound_thread_id=None,
        keep_updated=False,
        latest_seq=2,
        shared_at=NOW if shared else None,
        files=(entry_path,) if shared else None,
        revision=1,
        created_at=NOW,
        shared_seq=2 if shared else 0,
        audience=None,
        audience_team_id=None,
    )
    return ShareLink(
        code=CODE,
        workspace_id=WS_ID,
        kind=KIND_FILE,
        path=entry_path,
        port=None,
        title="Q4 Report",
        files=(entry_path,) if shared else None,
        shared_at=NOW if shared else None,
        created_at=NOW,
        revision=1,
        artifact=art,
    )


def _make_version(*, seq: int = 2, entry_path: str = ENTRY_PATH) -> Version:
    return Version(
        seq=seq,
        entry_path=entry_path,
        origin="owner",
        title="Q4 Report",
        label=None,
        byte_len=120,
        published_at=NOW,
    )


def _make_msg(
    *,
    comment_id: str,
    message_id: str,
    seq: int,
    written_by: str | None,
    body: str = "hello",
    author: str = "user",
    asked_agent: bool = False,
    request_key: str | None = None,
) -> SharedFileCommentMessage:
    return SharedFileCommentMessage(
        message_id=message_id,
        comment_id=comment_id,
        seq=seq,
        author=author,  # type: ignore[arg-type]
        body=body,
        written_by_user_id=written_by,
        written_by_name=USER_NAMES.get(written_by or ""),
        request_key=request_key,
        asked_agent=asked_agent,
        run_status="completed" if author == "agent" else None,
        created_at=NOW,
        updated_at=NOW,
    )


def _make_comment(
    *,
    artifact_id: str = ART_ID,
    comment_id: str | None = None,
    number: int = 1,
    created_by: str = MEMBER,
    status: str = "open",
    messages: tuple[SharedFileCommentMessage, ...] | None = None,
) -> SharedFileComment:
    cid = comment_id or str(uuid4())
    msgs = messages if messages is not None else (
        _make_msg(
            comment_id=cid,
            message_id=str(uuid4()),
            seq=1,
            written_by=created_by,
            body="Looks good",
        ),
    )
    return SharedFileComment(
        comment_id=cid,
        artifact_id=artifact_id,
        number=number,
        version_seq=2,
        path=ENTRY_PATH,
        file_sha256="a" * 64,
        title="Q4 Report",
        anchor={"kind": "text", "quote": "Revenue"},
        status=status,  # type: ignore[arg-type]
        created_by_user_id=created_by,
        created_by_name=USER_NAMES.get(created_by),
        created_at=NOW,
        updated_at=NOW,
        resolved_at=NOW if status == "resolved" else None,
        messages=msgs,
    )


def _wire_common(
    monkeypatch: pytest.MonkeyPatch,
    *,
    doc: SharedDocumentRecord | None,
    legacy_mon: MonitorRecord | None = None,
    colleague_sharing: bool = True,
    single_user: bool = False,
    public_links_ok: bool = True,
    publishing_enabled: bool = True,
) -> None:
    async def _tier(uid: str | None, *, conn: Any = None) -> str:
        return TIERS.get(str(uid or ""), "external")

    async def _revoked(_uid: str | None, *, conn: Any = None, bypass_cache: bool = False) -> bool:
        return False

    async def _owner_hidden(_uid: str | None, *, conn: Any = None) -> bool:
        return False

    async def _standing(_uid: str, **_kwargs: Any) -> Any:
        return SimpleNamespace(suspended=False)

    async def _serves_public(_uid: str | None) -> bool:
        return public_links_ok

    async def _get_doc(_aid: str) -> SharedDocumentRecord | None:
        return doc if doc and doc.artifact_id == _aid else None

    async def _get_mon(_aid: str) -> MonitorRecord | None:
        return legacy_mon if legacy_mon and legacy_mon.artifact_id == _aid else None

    monkeypatch.setattr(
        shared_doc_service,
        "has_capability",
        create_autospec(shared_doc_service.has_capability, return_value=colleague_sharing),
    )
    monkeypatch.setattr(
        shared_doc_service,
        "is_dalton_single_user_oss_mode",
        create_autospec(shared_doc_service.is_dalton_single_user_oss_mode, return_value=single_user),
    )
    monkeypatch.setattr(
        shared_doc_service,
        "get_user_tier",
        create_autospec(shared_doc_service.get_user_tier, side_effect=_tier),
    )
    monkeypatch.setattr(
        comments_service,
        "get_user_tier",
        create_autospec(comments_service.get_user_tier, side_effect=_tier),
    )
    monkeypatch.setattr(
        comments_db,
        "get_published_entry_path",
        create_autospec(
            comments_db.get_published_entry_path,
            return_value=doc.entry_path if doc is not None else "",
        ),
    )
    monkeypatch.setattr(
        shared_doc_service,
        "is_user_access_revoked",
        create_autospec(shared_doc_service.is_user_access_revoked, side_effect=_revoked),
    )
    monkeypatch.setattr(
        shared_doc_service,
        "is_owner_hidden_by_member_removal",
        create_autospec(shared_doc_service.is_owner_hidden_by_member_removal, side_effect=_owner_hidden),
    )
    monkeypatch.setattr(
        account_service,
        "read_standing",
        create_autospec(account_service.read_standing, side_effect=_standing),
    )
    monkeypatch.setattr(
        account_service,
        "serves_public_links",
        create_autospec(account_service.serves_public_links, side_effect=_serves_public),
    )
    monkeypatch.setattr(
        share_access,
        "serves_public_links",
        create_autospec(share_access.serves_public_links, side_effect=_serves_public),
    )
    monkeypatch.setattr(
        shared_doc_service,
        "get_shared_document_by_artifact_id",
        create_autospec(shared_doc_service.get_shared_document_by_artifact_id, side_effect=_get_doc),
    )
    monkeypatch.setattr(
        monitor_db,
        "get_monitor_by_artifact_id",
        create_autospec(monitor_db.get_monitor_by_artifact_id, side_effect=_get_mon),
    )
    monkeypatch.setattr(
        comments_service,
        "is_artifact_publishing_enabled",
        create_autospec(comments_service.is_artifact_publishing_enabled, return_value=publishing_enabled),
    )
    monkeypatch.setattr(
        shared_doc_service.artifacts_db,
        "get_version",
        create_autospec(
            shared_doc_service.artifacts_db.get_version,
            return_value=_make_version(),
        ),
    )


def _make_comments_app(caller: str | None) -> FastAPI:
    app = FastAPI()
    app.include_router(comments_router)
    app.dependency_overrides[get_current_user_id] = lambda: caller or ""
    return app


def _make_public_app(viewer: str | None) -> FastAPI:
    app = FastAPI()
    app.include_router(public_app.router)
    app.dependency_overrides[get_viewer] = lambda: Viewer(viewer)
    return app


def _expected_can_comment(visibility: str, identity: str | None) -> bool:
    if identity is None or identity == EXTERNAL:
        return False
    if visibility == "own":
        return False
    if visibility == "members":
        return identity in (OWNER, MEMBER)
    if visibility == "company":
        return identity in (OWNER, ADMIN, MEMBER, NON_MEMBER)
    if visibility == "public":
        return identity in (OWNER, ADMIN, MEMBER, NON_MEMBER)
    return False


@pytest.mark.asyncio
@pytest.mark.parametrize("visibility", ["own", "members", "company", "public"])
@pytest.mark.parametrize("identity", [OWNER, ADMIN, MEMBER, NON_MEMBER, EXTERNAL, None])
async def test_six_identities_x_four_visibilities_matrix_consistent(
    monkeypatch: pytest.MonkeyPatch,
    visibility: str,
    identity: str | None,
) -> None:
    doc = _make_doc(visibility=visibility, member_user_ids=(MEMBER,))
    link = _make_link(shared=(visibility == "public"))
    _wire_common(monkeypatch, doc=doc)
    from src.server.database import share_links as share_links_db

    monkeypatch.setattr(
        share_access,
        "get_link",
        create_autospec(share_access.get_link, return_value=link),
    )
    monkeypatch.setattr(
        share_links_db,
        "get_link",
        create_autospec(share_links_db.get_link, return_value=link),
    )
    monkeypatch.setattr(
        share_access,
        "db_get_workspace",
        create_autospec(
            share_access.db_get_workspace,
            return_value={"workspace_id": WS_ID, "user_id": OWNER, "name": "Research"},
        ),
    )
    async def _ws_access(_ws: Any, _uid: str) -> Any:
        return SimpleNamespace(ok=False)

    monkeypatch.setattr(
        share_access,
        "workspace_access",
        create_autospec(share_access.workspace_access, side_effect=_ws_access),
    )
    async def _verdict(coro: Any) -> str:
        await coro
        return "denied"

    monkeypatch.setattr(
        share_access,
        "verdict",
        create_autospec(share_access.verdict, side_effect=_verdict),
    )
    monkeypatch.setattr(
        comments_db,
        "list_comments",
        create_autospec(comments_db.list_comments, return_value=[]),
    )
    html_bytes = b"<!doctype html><html><head></head><body>Hi</body></html>"
    monkeypatch.setattr(
        monitor_service.artifacts_db,
        "get_version_file",
        create_autospec(
            monitor_service.artifacts_db.get_version_file,
            return_value=StoredVersionFile(
                user_id=OWNER,
                sha256="a" * 64,
                content_type="text/html; charset=utf-8",
                byte_len=len(html_bytes),
                content=html_bytes,
            ),
        ),
    )
    monkeypatch.setattr(
        public_app,
        "artifact_base",
        create_autospec(public_app.artifact_base, return_value=None),
    )

    expected = _expected_can_comment(visibility, identity)

    # 1) Single guard function
    resolved = await shared_doc_service.resolve_commentable_shared_document(ART_ID, identity)
    assert (resolved is not None) is expected

    # 2) Public share metadata
    async with AsyncClient(
        transport=ASGITransport(app=_make_public_app(identity)), base_url="http://t"
    ) as client:
        meta_resp = await client.get(f"/api/v1/public/shared/{CODE}")
    if expected:
        assert meta_resp.status_code == 200
        body = meta_resp.json()
        assert body["can_comment"] is True
        assert body["frame_base"].startswith("/api/v1/dalton/monitors/g/d1.")
        if visibility == "public":
            assert body["audience"] == PUBLIC
            assert "copyable" not in body
        else:
            assert body["audience"] == ORGANIZATION
            assert body["copyable"] is False
        if identity == OWNER:
            assert body["workspace"] == {"id": WS_ID, "path": ENTRY_PATH}
    else:
        if meta_resp.status_code == 200:
            assert "can_comment" not in meta_resp.json()

    # 3) Comments API
    if identity is not None:
        async with AsyncClient(
            transport=ASGITransport(app=_make_comments_app(identity)), base_url="http://t"
        ) as client:
            list_resp = await client.get(f"/api/v1/dalton/shared-files/{ART_ID}/comments")
        assert list_resp.status_code == (200 if expected else 404)

    # 4) Injected script (for signed-in viewers with a d1. grant)
    if identity is not None:
        grant = await monitor_grants.mint_shared_document_grant(ART_ID, identity, acl_revision=1)
        if expected:
            served = await shared_doc_service.serve_shared_document_file(
                grant.token, "2", ENTRY_PATH
            )
            assert bridge_for("comments").digest in dict(served.headers)["etag"]
        elif (identity == OWNER and visibility == "own") or (
            identity == EXTERNAL and visibility == "public"
        ):
            served = await shared_doc_service.serve_shared_document_file(
                grant.token, "2", ENTRY_PATH
            )
            assert bridge_for("view").digest in dict(served.headers)["etag"]
        else:
            with pytest.raises(HTTPException) as exc:
                await shared_doc_service.serve_shared_document_file(
                    grant.token, "2", ENTRY_PATH
                )
            assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_public_share_anonymous_and_external_metadata_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = _make_doc(visibility="public")
    link = _make_link(shared=True)
    _wire_common(monkeypatch, doc=doc)
    monkeypatch.setattr(share_access, "get_link", create_autospec(share_access.get_link, return_value=link))
    monkeypatch.setattr(
        share_access,
        "db_get_workspace",
        create_autospec(
            share_access.db_get_workspace,
            return_value={"workspace_id": WS_ID, "user_id": OWNER, "name": "Research"},
        ),
    )
    async def _ws_access(_ws: Any, _uid: str) -> Any:
        return SimpleNamespace()

    monkeypatch.setattr(
        share_access, "workspace_access", create_autospec(share_access.workspace_access, side_effect=_ws_access)
    )

    async def _verdict_denied(coro: Any) -> str:
        await coro
        return "denied"

    monkeypatch.setattr(share_access, "verdict", create_autospec(share_access.verdict, side_effect=_verdict_denied))
    monkeypatch.setattr(public_app, "artifact_base", create_autospec(public_app.artifact_base, return_value=None))

    expected_keys = {
        "kind",
        "access",
        "audience",
        "artifact_id",
        "name",
        "path",
        "title",
        "seq",
        "frame_base",
        "isolated",
        "expires_in",
    }
    for viewer in (None, EXTERNAL):
        async with AsyncClient(
            transport=ASGITransport(app=_make_public_app(viewer)), base_url="http://t"
        ) as client:
            resp = await client.get(f"/api/v1/public/shared/{CODE}")
        assert resp.status_code == 200
        payload = resp.json()
        assert set(payload.keys()) == expected_keys
        assert payload["audience"] == PUBLIC
        assert payload["access"] == "public"
        assert "can_comment" not in payload
        assert "/api/v1/artifacts/g/" in payload["frame_base"]


@pytest.mark.asyncio
async def test_public_share_respects_serves_public_links_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = _make_doc(visibility="public")
    _wire_common(monkeypatch, doc=doc, public_links_ok=False)
    assert await shared_doc_service.resolve_commentable_shared_document(ART_ID, NON_MEMBER) is None
    assert await shared_doc_service.resolve_commentable_shared_document(ART_ID, OWNER) is None


@pytest.mark.asyncio
async def test_owner_unshared_file_stays_live_view_and_shared_workspace_member_keeps_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unshared file (no dalton_shared_documents row)
    link_unshared = _make_link(shared=False)
    _wire_common(monkeypatch, doc=None)
    monkeypatch.setattr(share_access, "get_link", create_autospec(share_access.get_link, return_value=link_unshared))
    monkeypatch.setattr(
        share_access,
        "db_get_workspace",
        create_autospec(share_access.db_get_workspace, return_value={"workspace_id": WS_ID, "user_id": OWNER}),
    )
    async with AsyncClient(
        transport=ASGITransport(app=_make_public_app(OWNER)), base_url="http://t"
    ) as client:
        resp = await client.get(f"/api/v1/public/shared/{CODE}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["access"] == "owner"
    assert "can_comment" not in body
    assert "workspace" not in body

    # Shared workspace member opening unshared members doc keeps place
    doc = _make_doc(visibility="members", member_user_ids=(MEMBER,))
    shared_doc_service.get_shared_document_by_artifact_id.side_effect = None
    shared_doc_service.get_shared_document_by_artifact_id.return_value = doc
    async def _verdict_member(coro: Any) -> str:
        await coro
        return "member"

    async def _ws_access_member(_ws: Any, _uid: str) -> Any:
        return SimpleNamespace()

    monkeypatch.setattr(
        share_access, "verdict", create_autospec(share_access.verdict, side_effect=_verdict_member)
    )
    monkeypatch.setattr(
        share_access, "workspace_access", create_autospec(share_access.workspace_access, side_effect=_ws_access_member)
    )
    async with AsyncClient(
        transport=ASGITransport(app=_make_public_app(MEMBER)), base_url="http://t"
    ) as client:
        resp_m = await client.get(f"/api/v1/public/shared/{CODE}")
    assert resp_m.status_code == 200
    body_m = resp_m.json()
    assert body_m["can_comment"] is True
    assert body_m["workspace"] == {"id": WS_ID, "path": ENTRY_PATH}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["dashboard", "legacy_non_html_monitor", "stopped", "unpublished", "cap_off", "single_user"],
)
async def test_ineligible_targets_cannot_comment(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    doc: SharedDocumentRecord | None = None
    legacy: MonitorRecord | None = None
    colleague_sharing = True
    single_user = False

    if case == "dashboard":
        legacy = _make_monitor(entry_path=ENTRY_PATH)
    elif case == "legacy_non_html_monitor":
        legacy = _make_monitor(entry_path="notes/memo.md")
    elif case == "stopped":
        doc = _make_doc(visibility="own")
    elif case == "unpublished":
        doc = _make_doc(visibility="company", published_seq=0)
    elif case == "cap_off":
        doc = _make_doc(visibility="company")
        colleague_sharing = False
    elif case == "single_user":
        doc = _make_doc(visibility="company")
        single_user = True

    _wire_common(
        monkeypatch,
        doc=doc,
        legacy_mon=legacy,
        colleague_sharing=colleague_sharing,
        single_user=single_user,
    )
    assert await shared_doc_service.resolve_commentable_shared_document(ART_ID, MEMBER) is None
    async with AsyncClient(
        transport=ASGITransport(app=_make_comments_app(MEMBER)), base_url="http://t"
    ) as client:
        resp = await client.get(f"/api/v1/dalton/shared-files/{ART_ID}/comments")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_entry_vs_subpage_script_injection_etag_head_304(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = _make_doc(visibility="company", entry_path=ENTRY_PATH)
    _wire_common(monkeypatch, doc=doc)
    html_bytes = b"<!doctype html><html><head></head><body>Hi</body></html>"

    async def _get_vf(_aid: str, _seq: int, path: str) -> StoredVersionFile | None:
        if path in (ENTRY_PATH, SUB_PATH):
            return StoredVersionFile(
                user_id=OWNER,
                sha256="a" * 64,
                content_type="text/html; charset=utf-8",
                byte_len=len(html_bytes),
                content=html_bytes,
            )
        return None

    monkeypatch.setattr(
        monitor_service.artifacts_db,
        "get_version_file",
        create_autospec(monitor_service.artifacts_db.get_version_file, side_effect=_get_vf),
    )

    grant = await monitor_grants.mint_shared_document_grant(ART_ID, MEMBER, acl_revision=1)
    entry_get = await shared_doc_service.serve_shared_document_file(grant.token, "2", ENTRY_PATH)
    sub_get = await shared_doc_service.serve_shared_document_file(grant.token, "2", SUB_PATH)
    entry_etag = dict(entry_get.headers)["etag"]
    sub_etag = dict(sub_get.headers)["etag"]

    assert bridge_for("comments").digest in entry_etag
    assert bridge_for("view").digest in sub_etag
    assert entry_etag != sub_etag

    entry_head = await shared_doc_service.serve_shared_document_file(
        grant.token, "2", ENTRY_PATH, head=True
    )
    assert dict(entry_head.headers)["etag"] == entry_etag
    assert entry_head.body == b""
    assert "content-length" not in dict(entry_head.headers)

    entry_304 = await shared_doc_service.serve_shared_document_file(
        grant.token, "2", ENTRY_PATH, if_none_match=entry_etag
    )
    assert entry_304.status == 304

    stale_304 = await shared_doc_service.serve_shared_document_file(
        grant.token, "2", ENTRY_PATH, if_none_match=sub_etag
    )
    assert stale_304.status == 200


@pytest.mark.asyncio
async def test_request_validation_rejects_pictures_and_chart_anchor() -> None:
    req_create = CreateSharedFileCommentRequest.model_validate(
        {"anchor": {"kind": "text", "quote": "x"}, "body": "hi", "ask_agent": True}
    )
    assert req_create.ask_agent is True
    req_reply = AddSharedFileCommentMessageRequest.model_validate(
        {"body": "hi", "ask_agent": True}
    )
    assert req_reply.ask_agent is True
    with pytest.raises(Exception):
        CreateSharedFileCommentRequest.model_validate(
            {
                "anchor": {
                    "kind": "region",
                    "boxes": [{"x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "picture": "box-1"}],
                },
                "body": "hi",
            }
        )
    with pytest.raises(Exception):
        CreateSharedFileCommentRequest.model_validate(
            {"anchor": {"kind": "text", "quote": "x"}, "body": "hi", "pictures": []}
        )
    with pytest.raises(Exception):
        CreateSharedFileCommentRequest.model_validate(
            {"anchor": {"kind": "chart", "marks": [{"type": "point", "time": "2026-01-01", "price": 1.0}]}, "body": "hi"}
        )


def test_permission_flags_match_edit_resolve_and_delete_rules() -> None:
    doc = _make_doc(visibility="public")
    cid = str(uuid4())
    m1 = _make_msg(comment_id=cid, message_id=str(uuid4()), seq=1, written_by=MEMBER, body="first")
    comment = _make_comment(comment_id=cid, created_by=MEMBER, messages=(m1,))

    # Creator alone: can edit m1, resolve, delete
    c_creator = comments_service.serialize_comment(comment, doc=doc, caller_id=MEMBER, caller_tier="internal")
    assert c_creator.can_edit_message_id == m1.message_id
    assert c_creator.can_resolve is True
    assert c_creator.can_delete is True
    assert c_creator.delivery == "note"
    assert c_creator.unread == 0
    assert c_creator.agent_working is False
    assert c_creator.created_by_name == USER_NAMES[MEMBER]
    assert c_creator.messages[0].written_by == MEMBER
    assert c_creator.messages[0].written_by_name == USER_NAMES[MEMBER]

    # Admin on public doc is manager: can resolve & delete, cannot edit member's message
    c_admin = comments_service.serialize_comment(comment, doc=doc, caller_id=ADMIN, caller_tier="admin")
    assert c_admin.can_edit_message_id is None
    assert c_admin.can_resolve is True
    assert c_admin.can_delete is True

    # Non-member internal reader: cannot edit, resolve, or delete
    c_other = comments_service.serialize_comment(comment, doc=doc, caller_id=NON_MEMBER, caller_tier="internal")
    assert c_other.can_edit_message_id is None
    assert c_other.can_resolve is False
    assert c_other.can_delete is False

    # After another colleague replies, creator can no longer edit m1 or delete
    m2 = _make_msg(comment_id=cid, message_id=str(uuid4()), seq=2, written_by=NON_MEMBER, body="reply")
    comment_replied = _make_comment(comment_id=cid, created_by=MEMBER, messages=(m1, m2))
    c_creator_after = comments_service.serialize_comment(
        comment_replied, doc=doc, caller_id=MEMBER, caller_tier="internal"
    )
    assert c_creator_after.can_edit_message_id is None
    assert c_creator_after.can_delete is False
    assert comments_service.comment_delete_refusal(
        comment_replied, caller_id=MEMBER, is_manager=False
    ) == (409, "comment_has_replies")

    # After message asked_agent=True, creator cannot edit or delete
    m1_asked = _make_msg(
        comment_id=cid, message_id=m1.message_id, seq=1, written_by=MEMBER, asked_agent=True
    )
    comment_asked = _make_comment(comment_id=cid, created_by=MEMBER, messages=(m1_asked,))
    c_asked = comments_service.serialize_comment(
        comment_asked, doc=doc, caller_id=MEMBER, caller_tier="internal"
    )
    assert c_asked.can_edit_message_id is None
    assert c_asked.can_delete is False
    with pytest.raises(SharedCommentConflict) as exc_edit:
        comments_service.check_message_edit(comment_asked, m1.message_id, MEMBER)
    assert exc_edit.value.code == "comment_asked_agent"

    # When resolved, non-author gets 403 forbidden before 409 comment_resolved
    comment_resolved = _make_comment(comment_id=cid, created_by=MEMBER, status="resolved", messages=(m1,))
    c_res = comments_service.serialize_comment(
        comment_resolved, doc=doc, caller_id=MEMBER, caller_tier="internal"
    )
    assert c_res.can_edit_message_id is None
    with pytest.raises(SharedCommentForbidden) as exc_non_author:
        comments_service.check_message_edit(comment_resolved, m1.message_id, NON_MEMBER)
    assert exc_non_author.value.code == "forbidden"
    with pytest.raises(SharedCommentConflict) as exc_res:
        comments_service.check_message_edit(comment_resolved, m1.message_id, MEMBER)
    assert exc_res.value.code == "comment_resolved"


@pytest.mark.asyncio
async def test_cross_artifact_ids_and_publishing_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = _make_doc(visibility="company")
    _wire_common(monkeypatch, doc=doc, publishing_enabled=False)
    monkeypatch.setattr(comments_db, "list_comments", create_autospec(comments_db.list_comments, return_value=[]))
    monkeypatch.setattr(comments_db, "delete_comment_tx", create_autospec(comments_db.delete_comment_tx, return_value=None))

    async with AsyncClient(
        transport=ASGITransport(app=_make_comments_app(MEMBER)), base_url="http://t"
    ) as client:
        # GET and DELETE stay open when publishing is disabled
        assert (await client.get(f"/api/v1/dalton/shared-files/{ART_ID}/comments")).status_code == 200
        assert (await client.delete(f"/api/v1/dalton/shared-files/{ART_ID}/comments/{DOC_ID}")).status_code == 204
        # Writes return 403 artifact_publishing_disabled
        r_post = await client.post(
            f"/api/v1/dalton/shared-files/{ART_ID}/comments",
            json={"anchor": {"kind": "text", "quote": "Rev"}, "body": "Hi"},
        )
        assert r_post.status_code == 403
        assert r_post.json()["detail"] == {"code": "artifact_publishing_disabled"}
        r_patch = await client.patch(
            f"/api/v1/dalton/shared-files/{ART_ID}/comments/{DOC_ID}",
            json={"status": "resolved"},
        )
        assert r_patch.status_code == 403
        assert r_patch.json()["detail"] == {"code": "artifact_publishing_disabled"}

    # Cross-artifact comment_id / message_id returns 404
    monkeypatch.setattr(
        comments_service.is_artifact_publishing_enabled,
        "return_value",
        True,
    )
    monkeypatch.setattr(
        comments_db,
        "edit_message_tx",
        create_autospec(comments_db.edit_message_tx, side_effect=SharedCommentNotFound("missing")),
    )
    async with AsyncClient(
        transport=ASGITransport(app=_make_comments_app(MEMBER)), base_url="http://t"
    ) as client:
        r_cross = await client.patch(
            f"/api/v1/dalton/shared-files/{ART_ID}/comments/{DOC_ID}/messages/{MON_ID}",
            json={"body": "edited"},
        )
        assert r_cross.status_code == 404


@pytest.mark.asyncio
async def test_list_shared_documents_attaches_open_comment_count_in_one_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = _make_doc(visibility="public")
    legacy = _make_monitor(entry_path="legacy/memo.md", visibility="company")
    legacy = MonitorRecord(**{**legacy.__dict__, "artifact_id": OTHER_ART_ID})
    _wire_common(monkeypatch, doc=doc)
    monkeypatch.setattr(
        shared_doc_service,
        "list_all_shared_documents",
        create_autospec(shared_doc_service.list_all_shared_documents, return_value=[doc]),
    )
    monkeypatch.setattr(
        monitor_db,
        "list_all_monitors",
        create_autospec(monitor_db.list_all_monitors, return_value=[legacy]),
    )
    monkeypatch.setattr(
        shared_doc_service,
        "can_view_monitor",
        create_autospec(shared_doc_service.can_view_monitor, return_value=True),
    )
    count_spy = create_autospec(
        comments_db.count_open_comments_by_artifact,
        return_value={ART_ID: 3},
    )
    monkeypatch.setattr(comments_db, "count_open_comments_by_artifact", count_spy)

    internal_items = await shared_doc_service.list_shared_documents_for_user(NON_MEMBER)
    by_id = {item["artifact_id"]: item for item in internal_items}
    assert by_id[ART_ID]["open_comment_count"] == 3
    assert "open_comment_count" not in by_id[OTHER_ART_ID]
    count_spy.assert_awaited_once_with([ART_ID])

    count_spy.reset_mock()
    ext_items = await shared_doc_service.list_shared_documents_for_user(EXTERNAL)
    ext_by_id = {item["artifact_id"]: item for item in ext_items}
    assert "open_comment_count" not in ext_by_id[ART_ID]
    count_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_member_purge_clears_comment_name_snapshots() -> None:
    executed: list[tuple[str, tuple[Any, ...]]] = []

    class _Cur:
        rowcount = 1

        async def __aenter__(self) -> _Cur:
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

        async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
            executed.append((" ".join(sql.split()), params))

    class _Conn:
        def cursor(self) -> _Cur:
            return _Cur()

    stats = await purge_sql.execute_purge_db_in_tx(_Conn(), target_user_id=MEMBER)
    sql_texts = [s for s, _ in executed]
    assert any(
        "UPDATE dalton_shared_file_comments SET created_by_name = NULL WHERE created_by_user_id = %s" in s
        for s in sql_texts
    )
    assert any(
        "UPDATE dalton_shared_file_comment_messages SET written_by_name = NULL WHERE written_by_user_id = %s" in s
        for s in sql_texts
    )
    assert stats["shared_comment_names_cleared"] == 1
    assert stats["shared_comment_message_names_cleared"] == 1


@pytest.mark.asyncio
async def test_public_policy_off_blocks_d1_reads_for_get_head_304_and_subpage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = _make_doc(visibility="public", entry_path=ENTRY_PATH)
    _wire_common(monkeypatch, doc=doc, public_links_ok=False)
    html_bytes = b"<!doctype html><html><head></head><body>Hi</body></html>"
    monkeypatch.setattr(
        monitor_service.artifacts_db,
        "get_version_file",
        create_autospec(
            monitor_service.artifacts_db.get_version_file,
            return_value=StoredVersionFile(
                user_id=OWNER,
                sha256="a" * 64,
                content_type="text/html; charset=utf-8",
                byte_len=len(html_bytes),
                content=html_bytes,
            ),
        ),
    )
    grant = await monitor_grants.mint_shared_document_grant(ART_ID, NON_MEMBER, acl_revision=1)
    for kwargs in (
        {"path": ENTRY_PATH},
        {"path": ENTRY_PATH, "head": True},
        {"path": ENTRY_PATH, "if_none_match": '"a"'},
        {"path": SUB_PATH},
    ):
        path = str(kwargs.pop("path"))
        with pytest.raises(HTTPException) as exc:
            await shared_doc_service.serve_shared_document_file(
                grant.token, "2", path, **kwargs
            )
        assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_in_lock_checks_reuse_same_conn_and_skip_serves_public_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from psycopg import AsyncConnection, AsyncCursor
    from src.dalton.monitors import permissions as monitor_perms

    doc = _make_doc(visibility="public", entry_path=ENTRY_PATH)
    sentinel_conn = create_autospec(AsyncConnection, instance=True)
    cur = create_autospec(AsyncCursor, instance=True)
    cur.connection = sentinel_conn

    async def _exec(_sql: str, _params: Any = None) -> None:
        return None

    async def _fetchone() -> dict[str, Any]:
        return {"artifact_id": ART_ID, "path": ENTRY_PATH}

    cur.execute.side_effect = _exec
    cur.fetchone.side_effect = _fetchone

    seen_tier_conns: list[Any] = []
    seen_revoked_conns: list[Any] = []
    seen_phase_conns: list[Any] = []

    async def _tier(uid: str | None, *, conn: Any = None) -> str:
        seen_tier_conns.append(conn)
        return "internal"

    async def _revoked(_uid: str | None, *, conn: Any = None, bypass_cache: bool = False) -> bool:
        seen_revoked_conns.append(conn)
        return False

    async def _phase(_uid: str | None, *, conn: Any = None, bypass_cache: bool = False) -> str | None:
        seen_phase_conns.append(conn)
        return None

    serves_spy = create_autospec(account_service.serves_public_links, return_value=False)
    monkeypatch.setattr(
        shared_doc_service,
        "has_capability",
        create_autospec(shared_doc_service.has_capability, return_value=True),
    )
    monkeypatch.setattr(
        shared_doc_service,
        "is_dalton_single_user_oss_mode",
        create_autospec(shared_doc_service.is_dalton_single_user_oss_mode, return_value=False),
    )
    monkeypatch.setattr(
        shared_doc_service,
        "_select_doc_by_artifact_in_cur",
        create_autospec(shared_doc_service._select_doc_by_artifact_in_cur, return_value=doc),
    )
    monkeypatch.setattr(
        shared_doc_service,
        "get_user_tier",
        create_autospec(shared_doc_service.get_user_tier, side_effect=_tier),
    )
    monkeypatch.setattr(
        comments_db,
        "get_user_tier",
        create_autospec(comments_db.get_user_tier, side_effect=_tier),
    )
    monkeypatch.setattr(
        shared_doc_service,
        "is_user_access_revoked",
        create_autospec(shared_doc_service.is_user_access_revoked, side_effect=_revoked),
    )
    monkeypatch.setattr(
        monitor_perms,
        "get_user_active_removal_phase",
        create_autospec(monitor_perms.get_user_active_removal_phase, side_effect=_phase),
    )
    monkeypatch.setattr(account_service, "serves_public_links", serves_spy)

    _link_row, resolved, live_tier = await comments_db._lock_share_link_and_verify_in_cur(
        cur, artifact_id=ART_ID, viewer_id=NON_MEMBER
    )
    assert resolved == doc
    assert live_tier == "internal"
    assert seen_tier_conns and all(c is sentinel_conn for c in seen_tier_conns)
    assert seen_revoked_conns == [sentinel_conn]
    assert seen_phase_conns == [sentinel_conn]
    serves_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_downgraded_in_lock_cannot_delete_other_users_comment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager
    from psycopg import AsyncConnection, AsyncCursor

    doc = _make_doc(visibility="public")
    cid = str(uuid4())
    comment = _make_comment(comment_id=cid, created_by=MEMBER)

    # Pre-lock check sees ADMIN as admin; in-lock live read sees ADMIN downgraded to internal.
    _wire_common(monkeypatch, doc=doc)
    cur = create_autospec(AsyncCursor, instance=True)
    cur.connection = create_autospec(AsyncConnection, instance=True)
    cur.rowcount = 1

    @asynccontextmanager
    async def _tx():
        yield

    @asynccontextmanager
    async def _conn_cm():
        yield cur.connection

    @asynccontextmanager
    async def _cur_cm(*_args: Any, **_kwargs: Any):
        yield cur

    cur.connection.transaction.side_effect = _tx
    cur.connection.cursor.side_effect = _cur_cm

    monkeypatch.setattr(comments_db, "get_db_connection", _conn_cm)
    monkeypatch.setattr(
        comments_db,
        "_lock_share_link_and_verify_in_cur",
        create_autospec(
            comments_db._lock_share_link_and_verify_in_cur,
            return_value=({"artifact_id": ART_ID, "path": ENTRY_PATH}, doc, "internal"),
        ),
    )
    monkeypatch.setattr(
        comments_db,
        "_lock_comment_in_cur",
        create_autospec(comments_db._lock_comment_in_cur, return_value=comment),
    )

    with pytest.raises(HTTPException) as exc:
        await comments_service.delete_shared_file_comment(ART_ID, cid, caller_id=ADMIN)
    assert exc.value.status_code == 403
    assert exc.value.detail == {"code": "forbidden"}


@pytest.mark.asyncio
async def test_add_message_rejects_request_key_from_create_comment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager
    from psycopg import AsyncConnection, AsyncCursor

    doc = _make_doc(visibility="company")
    cid = str(uuid4())
    comment = _make_comment(comment_id=cid, created_by=MEMBER)
    rk = str(uuid4())

    cur = create_autospec(AsyncCursor, instance=True)
    cur.connection = create_autospec(AsyncConnection, instance=True)

    @asynccontextmanager
    async def _tx():
        yield

    @asynccontextmanager
    async def _conn_cm():
        yield cur.connection

    @asynccontextmanager
    async def _cur_cm(*_args: Any, **_kwargs: Any):
        yield cur

    cur.connection.transaction.side_effect = _tx
    cur.connection.cursor.side_effect = _cur_cm

    monkeypatch.setattr(comments_db, "get_db_connection", _conn_cm)
    monkeypatch.setattr(
        comments_db,
        "_lock_share_link_and_verify_in_cur",
        create_autospec(
            comments_db._lock_share_link_and_verify_in_cur,
            return_value=({"artifact_id": ART_ID, "path": ENTRY_PATH}, doc, "internal"),
        ),
    )
    monkeypatch.setattr(
        comments_db,
        "_lock_comment_in_cur",
        create_autospec(comments_db._lock_comment_in_cur, return_value=comment),
    )
    monkeypatch.setattr(
        comments_db,
        "_find_by_request_key_in_cur",
        create_autospec(
            comments_db._find_by_request_key_in_cur,
            return_value={"comment_id": cid, "seq": 1, "artifact_id": ART_ID},
        ),
    )

    with pytest.raises(SharedCommentConflict) as exc:
        await comments_db.add_message_tx(
            artifact_id=ART_ID,
            comment_id=cid,
            caller_id=MEMBER,
            body="reply reusing create key",
            request_key=rk,
        )
    assert exc.value.code == "request_key_conflict"
