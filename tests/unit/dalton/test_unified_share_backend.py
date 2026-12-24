"""Unit tests for Round 1 unified sharing backend (A1-A7, E3)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from psycopg import AsyncConnection, AsyncCursor

from src.dalton.monitors import (
    db as monitor_db,
    grants as monitor_grants,
    permissions as monitor_perms,
    service as monitor_service,
    shared_documents as shared_doc_service,
)
from src.dalton.monitors.models import (
    MonitorRecord,
    PublishMonitorRequest,
    SharedDocumentRecord,
    ShareDocumentRequest,
    SwitchShareModeRequest,
)
from src.dalton.monitors.router import router as monitors_router
from src.dalton.tools import monitor_tools
from src.dalton.tools.monitor_tools import build_dalton_monitor_tool
from src.server.app import public as public_app
from src.server.app import share_access
from src.server.database import artifacts as artifacts_db
from src.server.database import share_links as share_links_db
from src.server.database.artifacts import Artifact
from src.server.database.artifacts.versions import StoredVersionFile
from src.server.database.share_links import KIND_FILE, ShareLink
from src.server.preview_proxy.page_bridge import bridge_for
from src.server.services import account as account_service
from src.server.services.artifacts import snapshot as artifact_snapshot
from src.server.services.artifacts.manifest import ManifestEntry
from src.server.services.persistence.file import FilePersistenceService
from src.server.utils.api import get_current_user_id

NOW = datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)
WS_ID = "82000000-0000-4000-8000-000000000001"
ART_ID = "81000000-0000-4000-8000-000000000001"
MON_ID = "80000000-0000-4000-8000-000000000001"
DOC_ID = "83000000-0000-4000-8000-000000000001"
TEST_KEY = b"dalton-unified-share-test-key-32"

_ORIG_GET_CONN = monitor_db.get_db_connection


def _autospec_conn(cur: Any) -> Any:
    """A connection whose calls keep psycopg's signatures, answering with ``cur``."""

    @asynccontextmanager
    async def _transaction():
        yield

    conn = create_autospec(AsyncConnection, instance=True)
    conn.cursor.side_effect = lambda *_a, **_kw: cur
    conn.transaction.side_effect = lambda *_a, **_kw: _transaction()
    return conn


_ORIG_LOCK_OWNED = shared_doc_service.artifacts_records_db.lock_owned
_ORIG_RESOLVE_LIVE_TIER = monitor_db._resolve_live_tier_in_cur
_ORIG_PERMS_TIER = monitor_perms.get_user_tier
_ORIG_DOC_TIER = shared_doc_service.get_user_tier
_ORIG_MON_TIER = monitor_service.get_user_tier
_ORIG_DB_GET_WS = shared_doc_service.db_get_workspace
_ORIG_READ_STANDING = account_service.read_standing
_ORIG_GET_DOC_BY_ART_ID = shared_doc_service.get_shared_document_by_artifact_id
_ORIG_GET_DOC_BY_ART = shared_doc_service.get_shared_document_by_artifact
_ORIG_LIST_ALL_DOCS = shared_doc_service.list_all_shared_documents
_ORIG_GET_MON_BY_ART_ID = monitor_db.get_monitor_by_artifact_id
_ORIG_GET_MON_BY_ART = monitor_service.get_monitor_by_artifact
_ORIG_GET_MON_BY_ID = monitor_db.get_monitor_by_id
_ORIG_GET_MON_BY_SLUG = monitor_db.get_monitor_by_slug
_ORIG_LIST_ALL_MONS = monitor_db.list_all_monitors
_ORIG_OWNED_WS = monitor_tools.owned_workspace_on_computer


@pytest.fixture(autouse=True)
def _stub_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(monitor_grants._MONITOR_CODEC, "_key", TEST_KEY)
    monkeypatch.setattr(monitor_grants._SHARED_DOC_CODEC, "_key", TEST_KEY)


def _make_monitor(**overrides: Any) -> MonitorRecord:
    base: dict[str, Any] = dict(
        monitor_id=MON_ID,
        slug="alpha-board",
        artifact_id=ART_ID,
        owner_user_id="owner-1",
        title="Alpha Board",
        category="stocks",
        sort_order=0,
        visibility="members",
        published_seq=3,
        last_verified_seq=3,
        last_verified_at=NOW,
        keep_updated=True,
        source_kind="workspace",
        source_ref=f"{WS_ID}:dash/index.html",
        acl_revision=1,
        created_at=NOW,
        updated_at=NOW,
        artifact_code="htmlcode0001",
        workspace_id=WS_ID,
        entry_path="dash/index.html",
        owner_name="Alice",
        owner_email="alice@company.com",
        member_user_ids=("member-a",),
    )
    base.update(overrides)
    return MonitorRecord(**base)


def _make_doc(**overrides: Any) -> SharedDocumentRecord:
    base: dict[str, Any] = dict(
        doc_id=DOC_ID,
        artifact_id=ART_ID,
        owner_user_id="owner-1",
        title="Alpha Board",
        visibility="members",
        published_seq=3,
        keep_updated=True,
        acl_revision=2,
        created_at=NOW,
        updated_at=NOW,
        artifact_code="htmlcode0001",
        workspace_id=WS_ID,
        entry_path="dash/index.html",
        owner_name="Alice",
        owner_email="alice@company.com",
        member_user_ids=("member-a",),
    )
    base.update(overrides)
    return SharedDocumentRecord(**base)


def _make_artifact(**overrides: Any) -> Artifact:
    base: dict[str, Any] = dict(
        artifact_id=ART_ID,
        kind="file",
        code="htmlcode0001",
        workspace_id=WS_ID,
        path="dash/index.html",
        created_thread_id=None,
        bound_thread_id=None,
        keep_updated=False,
        latest_seq=5,  # workspace moved ahead of published version 3
        shared_at=None,
        files=None,
        revision=1,
        created_at=NOW,
        shared_seq=0,
    )
    base.update(overrides)
    return Artifact(**base)


class _InMemoryShareDB:
    """Minimal transactional double backing switch_share_mode_tx."""

    def __init__(
        self,
        *,
        artifact: Artifact,
        monitor: dict[str, Any] | None = None,
        monitor_members: set[str] | None = None,
        doc: dict[str, Any] | None = None,
        doc_members: set[str] | None = None,
    ) -> None:
        self.artifact = artifact
        self.monitor = dict(monitor) if monitor else None
        self.monitor_members: set[str] = set(monitor_members or ())
        self.doc = dict(doc) if doc else None
        self.doc_members: set[str] = set(doc_members or ())
        self.monitor_versions: set[tuple[str, int]] = set()
        self.doc_seq_counter = 1
        self.mon_seq_counter = 1

    def build_conn(self) -> Any:
        db = self

        class _Cur:
            def __init__(self) -> None:
                self._one: dict[str, Any] | None = None
                self._many: list[dict[str, Any]] = []

            async def __aenter__(self) -> "_Cur":
                return self

            async def __aexit__(self, *_a: Any) -> bool:
                return False

            async def execute(self, sql: str, params: Any = None) -> None:
                norm = " ".join(sql.split())
                self._one = None
                self._many = []
                if "FROM dalton_monitors WHERE artifact_id" in norm:
                    self._one = dict(db.monitor) if db.monitor else None
                elif "FROM dalton_shared_documents WHERE artifact_id" in norm:
                    self._one = dict(db.doc) if db.doc else None
                elif "SELECT user_id FROM dalton_monitor_members" in norm:
                    self._many = [{"user_id": u} for u in sorted(db.monitor_members)]
                elif "SELECT user_id FROM dalton_shared_document_members" in norm:
                    self._many = [{"user_id": u} for u in sorted(db.doc_members)]
                elif norm.startswith("INSERT INTO dalton_shared_documents"):
                    aid, owner, title, vis, pseq, keep, rev = params
                    doc_id = f"83000000-0000-4000-8000-0000000000{db.doc_seq_counter:02d}"
                    db.doc_seq_counter += 1
                    db.doc = {
                        "doc_id": doc_id,
                        "artifact_id": str(aid),
                        "owner_user_id": str(owner),
                        "title": str(title),
                        "visibility": vis,
                        "published_seq": int(pseq),
                        "keep_updated": bool(keep),
                        "acl_revision": int(rev),
                        "created_at": NOW,
                        "updated_at": NOW,
                        "artifact_code": db.artifact.code,
                        "workspace_id": db.artifact.workspace_id,
                        "entry_path": db.artifact.path,
                        "owner_name": "Alice",
                        "owner_email": "alice@company.com",
                    }
                    self._one = {"doc_id": doc_id}
                elif norm.startswith("DELETE FROM dalton_monitor_members"):
                    db.monitor_members.clear()
                elif norm.startswith("DELETE FROM dalton_shared_document_members"):
                    db.doc_members.clear()
                elif norm.startswith("UPDATE dalton_monitors SET visibility = 'own'"):
                    rev, _mon_id = params
                    assert db.monitor is not None
                    db.monitor["visibility"] = "own"
                    db.monitor["keep_updated"] = False
                    db.monitor["acl_revision"] = int(rev)
                elif norm.startswith("UPDATE dalton_monitors SET owner_user_id"):
                    owner, title, cat, vis, pseq, lvs, keep, rev, _mon_id = params
                    assert db.monitor is not None
                    db.monitor.update(
                        owner_user_id=str(owner),
                        title=str(title),
                        category=cat,
                        visibility=vis,
                        published_seq=int(pseq),
                        last_verified_seq=int(lvs),
                        keep_updated=bool(keep),
                        acl_revision=int(rev),
                    )
                elif norm.startswith("INSERT INTO dalton_monitors"):
                    slug, aid, owner, title, cat, vis, pseq, lvs, keep, sref, rev = params
                    mon_id = f"80000000-0000-4000-8000-0000000001{db.mon_seq_counter:02d}"
                    db.mon_seq_counter += 1
                    db.monitor = {
                        "monitor_id": mon_id,
                        "slug": str(slug),
                        "artifact_id": str(aid),
                        "owner_user_id": str(owner),
                        "title": str(title),
                        "category": cat,
                        "sort_order": 0,
                        "visibility": vis,
                        "published_seq": int(pseq),
                        "last_verified_seq": int(lvs),
                        "last_verified_at": NOW,
                        "keep_updated": bool(keep),
                        "source_kind": "workspace",
                        "source_ref": sref,
                        "acl_revision": int(rev),
                        "created_at": NOW,
                        "updated_at": NOW,
                        "artifact_code": db.artifact.code,
                        "workspace_id": db.artifact.workspace_id,
                        "entry_path": db.artifact.path,
                        "owner_name": "Alice",
                        "owner_email": "alice@company.com",
                    }
                    self._one = {"monitor_id": mon_id}
                elif norm.startswith("INSERT INTO dalton_monitor_versions"):
                    mon_id, seq = params
                    db.monitor_versions.add((str(mon_id), int(seq)))
                elif norm.startswith("DELETE FROM dalton_shared_documents"):
                    db.doc = None
                    db.doc_members.clear()
                elif "WHERE d.doc_id = %s::uuid" in norm:
                    if db.doc:
                        row = dict(db.doc)
                        row["member_user_ids"] = sorted(db.doc_members)
                        self._one = row
                elif "WHERE m.monitor_id = %s::uuid" in norm:
                    if db.monitor:
                        row = dict(db.monitor)
                        row["member_user_ids"] = sorted(db.monitor_members)
                        self._one = row

            async def executemany(self, sql: str, seq_params: Any) -> None:
                norm = " ".join(sql.split())
                if "dalton_shared_document_members" in norm:
                    for _doc_id, uid in seq_params:
                        db.doc_members.add(str(uid))
                elif "dalton_monitor_members" in norm:
                    for _mon_id, uid in seq_params:
                        db.monitor_members.add(str(uid))

            async def fetchone(self) -> dict[str, Any] | None:
                return self._one

            async def fetchall(self) -> list[dict[str, Any]]:
                return list(self._many)

        return _autospec_conn(_Cur())

    def doc_record(self) -> SharedDocumentRecord | None:
        if self.doc is None:
            return None
        row = dict(self.doc)
        row["member_user_ids"] = sorted(self.doc_members)
        return shared_doc_service._row_to_record(row)

    def mon_record(self) -> MonitorRecord | None:
        if self.monitor is None:
            return None
        row = dict(self.monitor)
        row["member_user_ids"] = sorted(self.monitor_members)
        return monitor_db._row_to_record(row)


def _wire_in_memory_db(
    monkeypatch: pytest.MonkeyPatch,
    db: _InMemoryShareDB,
    *,
    tiers: dict[str, str],
) -> None:
    @asynccontextmanager
    async def _conn_cm(*_args: Any, **_kw: Any):
        yield db.build_conn()

    async def _tier(uid: str | None) -> str:
        return tiers.get(str(uid or ""), "external")

    async def _tier_in_cur(_cur: Any, uid: str) -> str:
        return tiers.get(str(uid or ""), "external")

    monkeypatch.setattr(shared_doc_service, "get_db_connection", create_autospec(_ORIG_GET_CONN, side_effect=_conn_cm))
    monkeypatch.setattr(
        shared_doc_service.artifacts_records_db,
        "lock_owned",
        create_autospec(_ORIG_LOCK_OWNED, return_value=db.artifact),
    )
    async def _get_doc_by_art_id(artifact_id: str) -> SharedDocumentRecord | None:
        return db.doc_record() if db.doc and db.doc["artifact_id"] == str(artifact_id) else None

    async def _list_docs() -> list[SharedDocumentRecord]:
        return [d] if (d := db.doc_record()) else []

    async def _get_mon_by_art_id(artifact_id: str) -> MonitorRecord | None:
        return db.mon_record() if db.monitor and db.monitor["artifact_id"] == str(artifact_id) else None

    async def _get_mon_by_id(monitor_id: str) -> MonitorRecord | None:
        return db.mon_record() if db.monitor and db.monitor["monitor_id"] == str(monitor_id) else None

    async def _get_mon_by_slug(slug: str) -> MonitorRecord | None:
        return db.mon_record() if db.monitor and db.monitor["slug"] == slug else None

    async def _list_mons() -> list[MonitorRecord]:
        return [m] if (m := db.mon_record()) else []

    monkeypatch.setattr(
        shared_doc_service,
        "get_shared_document_by_artifact_id",
        create_autospec(_ORIG_GET_DOC_BY_ART_ID, side_effect=_get_doc_by_art_id),
    )
    monkeypatch.setattr(
        shared_doc_service,
        "list_all_shared_documents",
        create_autospec(_ORIG_LIST_ALL_DOCS, side_effect=_list_docs),
    )
    monkeypatch.setattr(
        monitor_db,
        "get_monitor_by_artifact_id",
        create_autospec(_ORIG_GET_MON_BY_ART_ID, side_effect=_get_mon_by_art_id),
    )
    monkeypatch.setattr(
        monitor_db,
        "get_monitor_by_id",
        create_autospec(_ORIG_GET_MON_BY_ID, side_effect=_get_mon_by_id),
    )
    monkeypatch.setattr(
        monitor_db,
        "get_monitor_by_slug",
        create_autospec(_ORIG_GET_MON_BY_SLUG, side_effect=_get_mon_by_slug),
    )
    monkeypatch.setattr(
        monitor_db,
        "list_all_monitors",
        create_autospec(_ORIG_LIST_ALL_MONS, side_effect=_list_mons),
    )
    monkeypatch.setattr(
        monitor_db,
        "_resolve_live_tier_in_cur",
        create_autospec(_ORIG_RESOLVE_LIVE_TIER, side_effect=_tier_in_cur),
    )
    monkeypatch.setattr(
        monitor_perms,
        "get_user_tier",
        create_autospec(_ORIG_PERMS_TIER, side_effect=_tier),
    )
    monkeypatch.setattr(
        shared_doc_service,
        "get_user_tier",
        create_autospec(_ORIG_DOC_TIER, side_effect=_tier),
    )
    monkeypatch.setattr(
        monitor_service,
        "get_user_tier",
        create_autospec(_ORIG_MON_TIER, side_effect=_tier),
    )
    monkeypatch.setattr(
        shared_doc_service,
        "db_get_workspace",
        create_autospec(
            _ORIG_DB_GET_WS,
            return_value={"workspace_id": WS_ID, "user_id": "owner-1"},
        ),
    )
    monkeypatch.setattr(
        account_service,
        "read_standing",
        create_autospec(
            _ORIG_READ_STANDING,
            return_value=SimpleNamespace(suspended=False),
        ),
    )


@pytest.mark.asyncio
async def test_roundtrip_switch_preserves_state_slug_and_revokes_prior_grants_forever(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _make_artifact(latest_seq=7)  # workspace diverged from published version 3
    db = _InMemoryShareDB(
        artifact=artifact,
        monitor={
            "monitor_id": MON_ID,
            "slug": "alpha-board",
            "artifact_id": ART_ID,
            "owner_user_id": "owner-1",
            "title": "Alpha Board",
            "category": "stocks",
            "sort_order": 0,
            "visibility": "members",
            "published_seq": 2,
            "last_verified_seq": 3,  # effective_seq = 3
            "last_verified_at": NOW,
            "keep_updated": True,
            "source_kind": "workspace",
            "source_ref": f"{WS_ID}:dash/index.html",
            "acl_revision": 1,
            "created_at": NOW,
            "updated_at": NOW,
            "artifact_code": artifact.code,
            "workspace_id": WS_ID,
            "entry_path": artifact.path,
            "owner_name": "Alice",
            "owner_email": "alice@company.com",
        },
        monitor_members={"member-a"},
    )
    _wire_in_memory_db(
        monkeypatch,
        db,
        tiers={"owner-1": "internal", "member-a": "internal", "outsider": "internal"},
    )
    capture_spy = create_autospec(artifact_snapshot.capture_workspace_monitor_snapshot)
    monkeypatch.setattr(artifact_snapshot, "capture_workspace_monitor_snapshot", capture_spy)

    # Initial grant before any switch
    m1_grant_v1 = await monitor_grants.mint_monitor_grant(MON_ID, "member-a", acl_revision=1)

    # Non-owner cannot switch
    with pytest.raises(HTTPException) as exc_forbid:
        await shared_doc_service.switch_share_mode(
            SwitchShareModeRequest(artifact_id=ART_ID, as_monitor=False),
            caller_id="outsider",
        )
    assert exc_forbid.value.status_code == 403

    # Initially appears ONLY in monitors list
    assert [m["artifact_id"] for m in await monitor_service.list_monitors_for_user("member-a")] == [ART_ID]
    assert await shared_doc_service.list_shared_documents_for_user("member-a") == []

    # Wrong keys return None (strict lookup double)
    assert await shared_doc_service.get_shared_document_by_artifact_id("00000000-0000-0000-0000-000000000000") is None
    assert await monitor_db.get_monitor_by_slug("does-not-exist") is None

    # Switch 1: Dashboard -> Regular Share via HTTP route
    app = FastAPI()
    app.include_router(monitors_router)
    app.dependency_overrides[get_current_user_id] = lambda: "owner-1"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.post(
            "/api/v1/dalton/monitors/shared-documents/switch",
            json={"artifact_id": ART_ID, "as_monitor": False},
        )
    assert resp.status_code == 200
    body1 = resp.json()
    assert body1["mode"] == "document"
    assert body1["switched"] is True
    assert body1["url"] == "/a/htmlcode0001"
    assert body1["document"]["published_seq"] == 3  # carried effective_seq, NOT latest_seq=7
    assert body1["document"]["visibility"] == "members"
    assert body1["document"]["member_user_ids"] == ["member-a"]
    assert body1["document"]["keep_updated"] is True
    assert body1["document"]["acl_revision"] == 2
    assert db.monitor is not None
    assert db.monitor["slug"] == "alpha-board"
    assert db.monitor["visibility"] == "own"
    assert db.monitor["keep_updated"] is False
    assert db.monitor_members == set()
    capture_spy.assert_not_called()

    # Old m1. grant revoked immediately
    with pytest.raises(HTTPException) as exc_m1:
        await monitor_service._authorize_grant(m1_grant_v1.token)
    assert exc_m1.value.status_code == 403

    # Exclusively in shared-documents list now
    assert await monitor_service.list_monitors_for_user("member-a") == []
    assert [d["artifact_id"] for d in await shared_doc_service.list_shared_documents_for_user("member-a")] == [ART_ID]
    assert await monitor_service.get_monitor_by_artifact(ART_ID, viewer_id="owner-1") is None
    assert await shared_doc_service.get_shared_document_by_artifact(ART_ID, viewer_id="owner-1") is not None

    # Mint d1. grant at revision 2
    d1_grant_v2 = await monitor_grants.mint_shared_document_grant(ART_ID, "member-a", acl_revision=2)

    # Switch 2: Regular Share -> Dashboard (restores original slug, deletes doc row, bumps rev to 3)
    res2 = await shared_doc_service.switch_share_mode(
        SwitchShareModeRequest(artifact_id=ART_ID, as_monitor=True),
        caller_id="owner-1",
    )
    assert res2["mode"] == "monitor"
    assert res2["switched"] is True
    assert res2["url"] == "/monitors/alpha-board"
    assert res2["monitor"]["slug"] == "alpha-board"
    assert res2["monitor"]["published_seq"] == 3
    assert res2["monitor"]["last_verified_seq"] == 3
    assert res2["monitor"]["visibility"] == "members"
    assert res2["monitor"]["member_user_ids"] == ["member-a"]
    assert res2["monitor"]["keep_updated"] is True
    assert res2["monitor"]["acl_revision"] == 3
    assert db.doc is None
    assert (MON_ID, 3) in db.monitor_versions
    capture_spy.assert_not_called()

    # BOTH old m1. (rev 1) and old d1. (rev 2) are rejected!
    with pytest.raises(HTTPException) as exc_m1_again:
        await monitor_service._authorize_grant(m1_grant_v1.token)
    assert exc_m1_again.value.status_code == 403
    with pytest.raises(HTTPException) as exc_d1:
        await shared_doc_service.serve_shared_document_file(d1_grant_v2.token, "3", "dash/index.html")
    assert exc_d1.value.status_code == 404

    # Exclusively in monitors list again
    assert [m["artifact_id"] for m in await monitor_service.list_monitors_for_user("member-a")] == [ART_ID]
    assert await shared_doc_service.list_shared_documents_for_user("member-a") == []

    # Switch 3: back to Regular Share -> acl_revision becomes 4, so d1_grant_v2 (rev 2) stays rejected with 403!
    res3 = await shared_doc_service.switch_share_mode(
        SwitchShareModeRequest(artifact_id=ART_ID, as_monitor=False),
        caller_id="owner-1",
    )
    assert res3["document"]["acl_revision"] == 4
    with pytest.raises(HTTPException) as exc_d1_rev:
        await shared_doc_service.serve_shared_document_file(d1_grant_v2.token, "3", "dash/index.html")
    assert exc_d1_rev.value.status_code == 403


@pytest.mark.asyncio
async def test_switch_rejects_data_job_and_non_html_to_monitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _make_artifact()
    job_db = _InMemoryShareDB(
        artifact=artifact,
        monitor={
            "monitor_id": MON_ID,
            "slug": "us-market",
            "artifact_id": ART_ID,
            "owner_user_id": "owner-1",
            "title": "US Market",
            "category": "us",
            "sort_order": 0,
            "visibility": "company",
            "published_seq": 1,
            "last_verified_seq": 1,
            "keep_updated": True,
            "source_kind": "data_job",
            "source_ref": "us-job",
            "acl_revision": 1,
            "created_at": NOW,
            "updated_at": NOW,
            "artifact_code": artifact.code,
            "workspace_id": WS_ID,
            "entry_path": "us-market/index.html",
        },
    )
    _wire_in_memory_db(monkeypatch, job_db, tiers={"owner-1": "admin"})
    with pytest.raises(HTTPException) as exc_job:
        await shared_doc_service.switch_share_mode(
            SwitchShareModeRequest(artifact_id=ART_ID, as_monitor=False),
            caller_id="owner-1",
        )
    assert exc_job.value.status_code == 400

    md_art = _make_artifact(path="notes/memo.md")
    md_db = _InMemoryShareDB(
        artifact=md_art,
        doc={
            "doc_id": DOC_ID,
            "artifact_id": ART_ID,
            "owner_user_id": "owner-1",
            "title": "Memo",
            "visibility": "company",
            "published_seq": 1,
            "keep_updated": False,
            "acl_revision": 1,
            "created_at": NOW,
            "updated_at": NOW,
            "artifact_code": md_art.code,
            "workspace_id": WS_ID,
            "entry_path": "notes/memo.md",
        },
    )
    _wire_in_memory_db(monkeypatch, md_db, tiers={"owner-1": "internal"})
    with pytest.raises(HTTPException) as exc_md:
        await shared_doc_service.switch_share_mode(
            SwitchShareModeRequest(artifact_id=ART_ID, as_monitor=True),
            caller_id="owner-1",
        )
    assert exc_md.value.status_code == 400


@pytest.mark.asyncio
async def test_html_shared_document_serves_bridged_entry_and_raw_assets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = _make_doc(acl_revision=2, published_seq=3)
    monkeypatch.setattr(
        shared_doc_service,
        "get_shared_document_by_artifact_id",
        create_autospec(shared_doc_service.get_shared_document_by_artifact_id, return_value=doc),
    )
    monkeypatch.setattr(
        account_service,
        "read_standing",
        create_autospec(
            account_service.read_standing, return_value=SimpleNamespace(suspended=False)
        ),
    )
    monkeypatch.setattr(
        shared_doc_service,
        "can_view_shared_document",
        create_autospec(shared_doc_service.can_view_shared_document, return_value=True),
    )
    html_bytes = b"<!doctype html><html><head></head><body>hi</body></html>"
    css_bytes = b"body { color: #111; }"

    async def _get_vf(_aid: str, _seq: int, path: str) -> StoredVersionFile | None:
        if path == "dash/index.html":
            return StoredVersionFile(
                user_id="owner-1",
                sha256="a" * 64,
                content_type="text/html; charset=utf-8",
                byte_len=len(html_bytes),
                content=html_bytes,
            )
        if path == "dash/style.css":
            return StoredVersionFile(
                user_id="owner-1",
                sha256="b" * 64,
                content_type="text/css; charset=utf-8",
                byte_len=len(css_bytes),
                content=css_bytes,
            )
        return None

    monkeypatch.setattr(
        shared_doc_service.artifacts_db,
        "get_version_file",
        create_autospec(shared_doc_service.artifacts_db.get_version_file, side_effect=_get_vf),
    )
    grant = await monitor_grants.mint_shared_document_grant(ART_ID, "member-a", acl_revision=2)
    served_html = await shared_doc_service.serve_shared_document_file(
        grant.token, "3", "dash/index.html"
    )
    bridge = bridge_for("view")
    html_headers = dict(served_html.headers)
    assert bridge.digest in html_headers["etag"]
    assert served_html.body != html_bytes
    assert int(html_headers["content-length"]) == len(served_html.body)

    served_head = await shared_doc_service.serve_shared_document_file(
        grant.token, "3", "dash/index.html", head=True
    )
    assert "content-length" not in dict(served_head.headers)

    served_css = await shared_doc_service.serve_shared_document_file(
        grant.token, "3", "dash/style.css"
    )
    assert served_css.body == css_bytes
    assert dict(served_css.headers)["etag"].strip('"') == "b" * 64


@pytest.mark.asyncio
async def test_old_links_both_directions_all_four_identities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tiers = {"owner-1": "internal", "member-a": "internal", "non-member": "internal"}

    async def _tier(uid: str | None) -> str:
        return tiers.get(str(uid or ""), "external")

    monkeypatch.setattr(monitor_perms, "get_user_tier", create_autospec(monitor_perms.get_user_tier, side_effect=_tier))
    monkeypatch.setattr(shared_doc_service, "get_user_tier", create_autospec(shared_doc_service.get_user_tier, side_effect=_tier))
    monkeypatch.setattr(monitor_service, "get_user_tier", create_autospec(monitor_service.get_user_tier, side_effect=_tier))

    # Direction A: switched dashboard -> regular share (/monitors/<slug> & /m/<slug>)
    deactivated_mon = _make_monitor(visibility="own", keep_updated=False, acl_revision=2)
    members_doc = _make_doc(visibility="members", member_user_ids=("member-a",), acl_revision=2)
    monkeypatch.setattr(monitor_db, "get_monitor_by_slug", create_autospec(monitor_db.get_monitor_by_slug, return_value=deactivated_mon))
    monkeypatch.setattr(shared_doc_service, "get_shared_document_by_artifact_id", create_autospec(shared_doc_service.get_shared_document_by_artifact_id, return_value=members_doc))

    assert await monitor_service.get_monitor_detail("alpha-board", viewer_id="owner-1") == {"redirect_to": "/a/htmlcode0001"}
    assert await monitor_service.get_monitor_detail("alpha-board", viewer_id="member-a") == {"redirect_to": "/a/htmlcode0001"}
    with pytest.raises(HTTPException) as exc_nm:
        await monitor_service.get_monitor_detail("alpha-board", viewer_id="non-member")
    assert exc_nm.value.status_code == 403
    assert "htmlcode0001" not in str(exc_nm.value.detail)
    with pytest.raises(HTTPException) as exc_m_anon:
        await monitor_service.get_public_monitor_detail("alpha-board")
    assert exc_m_anon.value.status_code == 404

    # Public regular share redirects /m/<slug> to /a/<code>
    public_doc = _make_doc(visibility="public", member_user_ids=(), acl_revision=3)
    monkeypatch.setattr(shared_doc_service, "get_shared_document_by_artifact_id", create_autospec(_ORIG_GET_DOC_BY_ART_ID, return_value=public_doc))
    assert await monitor_service.get_public_monitor_detail("alpha-board") == {"redirect_to": "/a/htmlcode0001"}

    # Direction B: active dashboard (/a/<code>)
    active_members_mon = _make_monitor(visibility="members", member_user_ids=("member-a",), acl_revision=3)
    monkeypatch.setattr(shared_doc_service, "get_shared_document_by_artifact_id", create_autospec(_ORIG_GET_DOC_BY_ART_ID, return_value=None))
    monkeypatch.setattr(monitor_db, "get_monitor_by_artifact_id", create_autospec(_ORIG_GET_MON_BY_ART_ID, return_value=active_members_mon))
    link_unshared = ShareLink(
        code="htmlcode0001",
        workspace_id=WS_ID,
        kind=KIND_FILE,
        path="dash/index.html",
        port=None,
        title="Alpha Board",
        files=None,
        shared_at=None,
        created_at=NOW,
        artifact=_make_artifact(shared_at=None),
    )
    monkeypatch.setattr(share_links_db, "get_link", create_autospec(share_links_db.get_link, return_value=link_unshared))

    owner_meta = await shared_doc_service.attach_monitor_redirect_to_metadata(
        {"kind": "file", "access": "owner"}, link=link_unshared, viewer_id="owner-1"
    )
    assert owner_meta["redirect_to"] == "/monitors/alpha-board"
    member_redirect = await shared_doc_service.resolve_monitor_redirect_for_share_code("htmlcode0001", "member-a")
    assert member_redirect == {"kind": "file", "artifact_id": ART_ID, "redirect_to": "/monitors/alpha-board"}
    assert await shared_doc_service.resolve_monitor_redirect_for_share_code("htmlcode0001", "non-member") is None
    assert await shared_doc_service.resolve_monitor_redirect_for_share_code("htmlcode0001", None) is None

    # Public dashboard keeps anonymous /a/<code> unchanged (no redirect_to)
    active_public_mon = _make_monitor(visibility="public", member_user_ids=(), acl_revision=4)
    monkeypatch.setattr(monitor_db, "get_monitor_by_artifact_id", create_autospec(_ORIG_GET_MON_BY_ART_ID, return_value=active_public_mon))
    link_public = ShareLink(
        code="htmlcode0001",
        workspace_id=WS_ID,
        kind=KIND_FILE,
        path="dash/index.html",
        port=None,
        title="Alpha Board",
        files=None,
        shared_at=NOW,
        created_at=NOW,
        artifact=_make_artifact(shared_at=NOW, shared_seq=3),
    )
    anon_meta = await shared_doc_service.attach_monitor_redirect_to_metadata(
        {"kind": "file", "access": "public"}, link=link_public, viewer_id=None
    )
    assert "redirect_to" not in anon_meta
    signed_in_pub_meta = await shared_doc_service.attach_monitor_redirect_to_metadata(
        {"kind": "file", "access": "public"}, link=link_public, viewer_id="non-member"
    )
    assert signed_in_pub_meta["redirect_to"] == "/monitors/alpha-board"

    # Real FastAPI route check on GET /api/v1/public/shared/{code} (owner, member, non-member, anonymous)
    from src.server.services.file_grants import FileGrant
    from src.server.utils.api import Viewer, get_viewer

    monkeypatch.setattr(share_access, "get_link", create_autospec(share_access.get_link, return_value=link_unshared))
    monkeypatch.setattr(
        share_access,
        "db_get_workspace",
        create_autospec(share_access.db_get_workspace, return_value={"workspace_id": WS_ID, "user_id": "owner-1"}),
    )
    monkeypatch.setattr(
        public_app,
        "mint_file_grant",
        create_autospec(
            public_app.mint_file_grant,
            return_value=FileGrant(token="fg-owner", workspace_id=WS_ID, expires_at=9999999999),
        ),
    )
    monkeypatch.setattr(monitor_db, "get_monitor_by_artifact_id", create_autospec(_ORIG_GET_MON_BY_ART_ID, return_value=active_members_mon))
    app = FastAPI()
    app.include_router(public_app.router)
    current_viewer: dict[str, str | None] = {"uid": None}
    app.dependency_overrides[get_viewer] = lambda: Viewer(current_viewer["uid"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        # Owner gets owner metadata + redirect_to
        current_viewer["uid"] = "owner-1"
        r_owner = await client.get("/api/v1/public/shared/htmlcode0001")
        assert r_owner.status_code == 200
        assert r_owner.json()["redirect_to"] == "/monitors/alpha-board"

        # Authorized member gets redirect_to via 404 fallback hook
        current_viewer["uid"] = "member-a"
        r_member = await client.get("/api/v1/public/shared/htmlcode0001")
        assert r_member.status_code == 200
        assert r_member.json()["redirect_to"] == "/monitors/alpha-board"

        # Non-member gets 404 with no slug leaked
        current_viewer["uid"] = "non-member"
        r_nm = await client.get("/api/v1/public/shared/htmlcode0001")
        assert r_nm.status_code == 404
        assert "alpha-board" not in r_nm.text

        # Anonymous gets 404 with no slug leaked
        current_viewer["uid"] = None
        r_anon = await client.get("/api/v1/public/shared/htmlcode0001")
        assert r_anon.status_code == 404
        assert "alpha-board" not in r_anon.text


@pytest.mark.asyncio
async def test_publish_across_modes_returns_409_and_predicate_allows_html_docs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_ARTIFACT_PUBLISHING_ENABLED", "1")
    monkeypatch.setattr(monitor_perms, "get_user_tier", create_autospec(monitor_perms.get_user_tier, return_value="internal"))
    monkeypatch.setattr(shared_doc_service, "get_user_tier", create_autospec(shared_doc_service.get_user_tier, return_value="internal"))
    monkeypatch.setattr(monitor_service, "get_user_tier", create_autospec(monitor_service.get_user_tier, return_value="internal"))
    ws = {"workspace_id": WS_ID, "user_id": "owner-1", "status": "stopped"}
    monkeypatch.setattr(shared_doc_service, "owned_workspace_on_computer", create_autospec(shared_doc_service.owned_workspace_on_computer, return_value=ws))
    monkeypatch.setattr(monitor_service, "owned_workspace_on_computer", create_autospec(monitor_service.owned_workspace_on_computer, return_value=ws))
    monkeypatch.setattr(shared_doc_service, "owner_work_dir", create_autospec(shared_doc_service.owner_work_dir, return_value="/ws"))
    monkeypatch.setattr(monitor_service, "owner_work_dir", create_autospec(monitor_service.owner_work_dir, return_value="/ws"))
    monkeypatch.setattr(shared_doc_service, "previous_dir_names_of", create_autospec(shared_doc_service.previous_dir_names_of, return_value=()))
    monkeypatch.setattr(monitor_service, "previous_dir_names_of", create_autospec(monitor_service.previous_dir_names_of, return_value=()))
    monkeypatch.setattr(artifacts_db, "ensure_artifact", create_autospec(artifacts_db.ensure_artifact, return_value=_make_artifact()))

    # 1) HTML regular share -> publish as monitor returns 409
    monkeypatch.setattr(shared_doc_service, "get_shared_document_by_artifact_id", create_autospec(_ORIG_GET_DOC_BY_ART_ID, return_value=_make_doc()))
    with pytest.raises(HTTPException) as exc_to_mon:
        await monitor_service.publish_workspace_monitor(
            PublishMonitorRequest(workspace_id=WS_ID, path="dash/index.html", visibility="own"),
            caller_id="owner-1",
        )
    assert exc_to_mon.value.status_code == 409

    # 2) HTML active monitor -> publish as regular share returns 409
    monkeypatch.setattr(shared_doc_service, "get_shared_document_by_artifact_id", create_autospec(_ORIG_GET_DOC_BY_ART_ID, return_value=None))
    monkeypatch.setattr(monitor_db, "get_monitor_by_artifact_id", create_autospec(_ORIG_GET_MON_BY_ART_ID, return_value=_make_monitor()))
    with pytest.raises(HTTPException) as exc_to_doc:
        await shared_doc_service.share_workspace_document(
            ShareDocumentRequest(workspace_id=WS_ID, path="dash/index.html", visibility="own"),
            caller_id="owner-1",
        )
    assert exc_to_doc.value.status_code == 409

    # 3) SQL predicate allows HTML doc rows while still excluding unsuperseded legacy HTML monitors
    pred = shared_doc_service.active_shared_document_sql_predicate()
    assert pred.startswith("((d.doc_id IS NOT NULL")
    assert r"COALESCE(l.path, '') !~* '\.html?$'" in pred
    assert "d.doc_id IS NULL" in pred

    # 4) Unshare downgrade targets effective side only
    executed: list[str] = []
    cur = create_autospec(AsyncCursor, instance=True)

    async def _exec(sql: str, _params: Any = None) -> None:
        norm = " ".join(sql.split())
        executed.append(norm)
        if "FROM dalton_monitors" in norm:
            cur._row = {"monitor_id": MON_ID, "visibility": "public", "keep_updated": True}
        elif "FROM dalton_shared_documents" in norm:
            cur._row = {"doc_id": DOC_ID, "visibility": "company"}
        else:
            cur._row = None

    cur.execute.side_effect = _exec
    cur.fetchone.side_effect = lambda: cur._row
    await shared_doc_service.downgrade_dalton_share_on_unshare_in_cur(cur, ART_ID, entry_path="dash/index.html")
    assert any("UPDATE dalton_shared_documents SET visibility = 'own'" in s for s in executed)
    assert not any("UPDATE dalton_monitors" in s for s in executed)


@pytest.mark.asyncio
async def test_dalton_monitor_tool_as_monitor_matrix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_ARTIFACT_PUBLISHING_ENABLED", "1")
    monkeypatch.setattr(monitor_tools, "get_user_tier", create_autospec(monitor_tools.get_user_tier, return_value="internal"))
    monkeypatch.setattr(
        monitor_tools,
        "owned_workspace_on_computer",
        create_autospec(
            monitor_tools.owned_workspace_on_computer,
            return_value={"workspace_id": WS_ID, "user_id": "owner-1", "status": "stopped", "dir_name": "ws", "computer_root_dir": "/ws"},
        ),
    )
    monkeypatch.setattr(
        FilePersistenceService,
        "get_file_tree",
        create_autospec(FilePersistenceService.get_file_tree, return_value=[{"path": "dash.html", "size": 100}, {"path": "memo.md", "size": 50}]),
    )
    monkeypatch.setattr(
        artifacts_db,
        "ensure_artifact",
        create_autospec(artifacts_db.ensure_artifact, side_effect=lambda ws_id, path, **_kw: _make_artifact(workspace_id=ws_id, path=path)),
    )
    snap = artifact_snapshot.Snapshot(
        entries=[ManifestEntry(path="dash.html", size=100, reason="entry")],
        left_out=[],
        files=[],
        blobs={},
        title="Dash",
    )
    snap_spy = create_autospec(
        artifact_snapshot.status,
        return_value=artifact_snapshot.Status(snapshot=snap, latest_seq=0, changed=None, drift=None),
    )
    monkeypatch.setattr(artifact_snapshot, "status", snap_spy)
    switch_spy = create_autospec(
        shared_doc_service.switch_share_mode,
        side_effect=lambda req, **_kw: (
            {
                "mode": "monitor",
                "switched": True,
                "monitor": {
                    "slug": "alpha-board",
                    "title": "Dash",
                    "visibility": "members",
                    "category": req.category or "stocks",
                    "published_seq": 3,
                    "keep_updated": True,
                    "updated_at": NOW.isoformat(),
                },
                "url": "/monitors/alpha-board",
            }
            if req.as_monitor
            else {
                "mode": "document",
                "switched": True,
                "document": {
                    "artifact_id": ART_ID,
                    "artifact_code": "htmlcode0001",
                    "title": "Dash",
                    "visibility": "members",
                    "published_seq": 3,
                    "keep_updated": True,
                    "url": "/a/htmlcode0001",
                    "updated_at": NOW.isoformat(),
                },
                "url": "/a/htmlcode0001",
            }
        ),
    )
    share_spy = create_autospec(
        shared_doc_service.share_workspace_document,
        return_value={"document": {"artifact_id": ART_ID, "artifact_code": "htmlcode0001", "title": "Dash", "visibility": "own", "published_seq": 1, "url": "/a/htmlcode0001", "updated_at": NOW.isoformat()}, "cut": True},
    )
    pub_spy = create_autospec(
        monitor_service.publish_workspace_monitor,
        return_value={"monitor": {"slug": "alpha-board", "title": "Dash", "visibility": "own", "published_seq": 1, "updated_at": NOW.isoformat()}, "versions": [{"seq": 1, "published_at": NOW.isoformat()}], "cut": True},
    )
    monkeypatch.setattr(shared_doc_service, "switch_share_mode", switch_spy)
    monkeypatch.setattr(shared_doc_service, "share_workspace_document", share_spy)
    monkeypatch.setattr(monitor_service, "publish_workspace_monitor", pub_spy)

    tool = build_dalton_monitor_tool()
    cfg = {"configurable": {"user_id": "owner-1", "workspace_id": WS_ID, "thread_id": "t1"}}

    # 1) First share without as_monitor -> regular share (/a/<code>)
    monkeypatch.setattr(shared_doc_service, "get_shared_document_by_artifact", create_autospec(_ORIG_GET_DOC_BY_ART, return_value=None))
    monkeypatch.setattr(monitor_service, "get_monitor_by_artifact", create_autospec(_ORIG_GET_MON_BY_ART, return_value=None))
    res_new = await tool.ainvoke({"action": "publish", "path": "dash.html"}, config=cfg)
    assert "/a/htmlcode0001" in res_new
    switch_spy.assert_not_called()
    share_spy.assert_awaited_once()
    pub_spy.assert_not_called()

    # 2) Existing dashboard without as_monitor -> stays dashboard and preserves settings without confirmation
    share_spy.reset_mock()
    snap_spy.reset_mock()
    monkeypatch.setattr(
        monitor_service,
        "get_monitor_by_artifact",
        create_autospec(
            _ORIG_GET_MON_BY_ART,
            return_value={
                "slug": "alpha-board",
                "title": "Existing Dash",
                "visibility": "members",
                "member_user_ids": ["member-a"],
                "keep_updated": True,
                "category": "stocks",
            },
        ),
    )
    res_keep = await tool.ainvoke({"action": "publish", "path": "dash.html"}, config=cfg)
    assert "/monitors/alpha-board" in res_keep
    switch_spy.assert_not_called()
    pub_spy.assert_awaited_once()
    kept_req = pub_spy.await_args.args[0]
    assert kept_req.visibility == "members"
    assert kept_req.member_user_ids == ["member-a"]
    assert kept_req.keep_updated is True
    assert kept_req.category == "stocks"
    assert kept_req.title == "Existing Dash"
    share_spy.assert_not_called()

    # 3) Existing dashboard with as_monitor=False + mutating setting -> refused, nothing runs
    pub_spy.reset_mock()
    snap_spy.reset_mock()
    import json

    for extra_arg in (
        {"visibility": "company"},
        {"member_names_or_emails": ["member-a"]},
        {"keep_updated": False},
    ):
        err_res = json.loads(
            await tool.ainvoke(
                {"action": "publish", "path": "dash.html", "as_monitor": False, **extra_arg},
                config=cfg,
            )
        )
        assert err_res["ok"] is False
        switch_spy.assert_not_called()
        snap_spy.assert_not_called()
        share_spy.assert_not_called()
        pub_spy.assert_not_called()

    # 4) Existing dashboard with as_monitor=False -> switch ONLY (no snapshot, no publish), returns new link & note
    res_to_doc = json.loads(
        await tool.ainvoke({"action": "publish", "path": "dash.html", "as_monitor": False}, config=cfg)
    )
    assert res_to_doc["ok"] is True
    assert res_to_doc["switched"] is True
    assert res_to_doc["url"] == "/a/htmlcode0001"
    assert "已改为普通分享" in res_to_doc["note"]
    switch_spy.assert_awaited_once()
    assert switch_spy.await_args.args[0].as_monitor is False
    snap_spy.assert_not_called()
    share_spy.assert_not_called()
    pub_spy.assert_not_called()

    # 5) Existing regular share with as_monitor=True -> switch ONLY (no snapshot, no publish)
    switch_spy.reset_mock()
    monkeypatch.setattr(
        shared_doc_service,
        "get_shared_document_by_artifact",
        create_autospec(
            _ORIG_GET_DOC_BY_ART,
            return_value={
                "artifact_id": ART_ID,
                "visibility": "members",
                "member_user_ids": ["member-a"],
                "keep_updated": True,
                "title": "Existing Doc",
            },
        ),
    )
    monkeypatch.setattr(monitor_service, "get_monitor_by_artifact", create_autospec(_ORIG_GET_MON_BY_ART, return_value=None))
    res_to_mon = json.loads(
        await tool.ainvoke({"action": "publish", "path": "dash.html", "as_monitor": True, "category": "stocks"}, config=cfg)
    )
    assert res_to_mon["ok"] is True
    assert res_to_mon["switched"] is True
    assert res_to_mon["url"] == "/monitors/alpha-board"
    assert "已改为监控面板" in res_to_mon["note"]
    switch_spy.assert_awaited_once()
    assert switch_spy.await_args.args[0].as_monitor is True
    assert switch_spy.await_args.args[0].category == "stocks"
    snap_spy.assert_not_called()
    pub_spy.assert_not_called()
    share_spy.assert_not_called()

    # 6) pending_outbound_confirm blocks switch before calling switch_share_mode
    switch_spy.reset_mock()
    from src.dalton import settings as dalton_settings

    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_sharing_auth_enabled",
        create_autospec(dalton_settings.is_dalton_sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        monitor_tools,
        "owned_workspace_on_computer",
        create_autospec(
            _ORIG_OWNED_WS,
            return_value={
                "workspace_id": WS_ID,
                "user_id": "owner-1",
                "status": "stopped",
                "dir_name": "ws",
                "computer_root_dir": "/ws",
                "config": {"pending_outbound_confirm": {"pause_token": "tok-1"}},
            },
        ),
    )
    res_paused = json.loads(
        await tool.ainvoke({"action": "publish", "path": "dash.html", "as_monitor": True}, config=cfg)
    )
    assert res_paused["ok"] is False
    assert res_paused["code"] == "pending_outbound_confirm"
    switch_spy.assert_not_called()


@pytest.mark.asyncio
async def test_republish_and_update_on_switched_monitor_return_clear_error_with_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    monkeypatch.setenv("DALTON_ARTIFACT_PUBLISHING_ENABLED", "1")
    monkeypatch.setattr(monitor_tools, "get_user_tier", create_autospec(monitor_tools.get_user_tier, return_value="internal"))
    monkeypatch.setattr(
        monitor_service,
        "get_monitor_detail",
        create_autospec(
            monitor_service.get_monitor_detail,
            return_value={"redirect_to": "/a/htmlcode0001"},
        ),
    )
    repub_spy = create_autospec(monitor_service.republish_workspace_monitor)
    upd_spy = create_autospec(monitor_service.update_monitor_settings)
    monkeypatch.setattr(monitor_service, "republish_workspace_monitor", repub_spy)
    monkeypatch.setattr(monitor_service, "update_monitor_settings", upd_spy)

    tool = build_dalton_monitor_tool()
    cfg = {"configurable": {"user_id": "owner-1", "workspace_id": WS_ID, "thread_id": "t1"}}

    for args in (
        {"action": "republish", "slug": "alpha-board"},
        {"action": "update", "slug": "alpha-board", "title": "New Title"},
    ):
        res = json.loads(await tool.ainvoke(args, config=cfg))
        assert res["ok"] is False
        assert "普通分享" in res["error"]
        assert "publish" in res["error"]
        assert "/a/htmlcode0001" in res["error"]
        assert res["redirect_to"] == "/a/htmlcode0001"
    repub_spy.assert_not_called()
    upd_spy.assert_not_called()


@pytest.mark.asyncio
async def test_file_save_triggers_auto_update_when_only_shared_document_has_keep_updated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton import artifact_following
    from src.server.services.artifacts import following

    # 1) SQL checks both dalton_monitors and dalton_shared_documents
    captured_sql: list[str] = []
    cur = create_autospec(AsyncCursor, instance=True)

    async def _exec(sql: str, _params: Any = None) -> None:
        captured_sql.append(" ".join(sql.split()))

    cur.execute.side_effect = _exec
    cur.fetchone.return_value = (1,)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False

    @asynccontextmanager
    async def _conn_cm(*_args: Any, **_kw: Any):
        yield _autospec_conn(cur)

    monkeypatch.setattr(monitor_db, "get_db_connection", create_autospec(_ORIG_GET_CONN, side_effect=_conn_cm))
    assert await monitor_db.has_workspace_auto_update_monitors(WS_ID) is True
    assert any("dalton_shared_documents" in s and "keep_updated = TRUE" in s for s in captured_sql)

    # 2) following._after_change proceeds when only shared docs have keep_updated=TRUE
    monkeypatch.setattr(artifacts_db, "list_kept_updated", create_autospec(artifacts_db.list_kept_updated, return_value=[]))
    monkeypatch.setattr(following, "claim_change_pass", create_autospec(following.claim_change_pass, return_value=True))
    monkeypatch.setattr(following, "settle_change_pass", create_autospec(following.settle_change_pass, return_value=None))
    repub_mon_spy = create_autospec(monitor_service.republish_workspace_monitors_after_turn, return_value=None)
    repub_doc_spy = create_autospec(shared_doc_service.republish_workspace_shared_documents_after_turn, return_value=None)
    monkeypatch.setattr(monitor_service, "republish_workspace_monitors_after_turn", repub_mon_spy)
    monkeypatch.setattr(shared_doc_service, "republish_workspace_shared_documents_after_turn", repub_doc_spy)
    monkeypatch.setattr(artifact_following, "publishing_disabled", create_autospec(artifact_following.publishing_disabled, return_value=False))

    await following._after_change(WS_ID, "owner-1")
    repub_doc_spy.assert_awaited_once_with(workspace_id=WS_ID)
    repub_mon_spy.assert_awaited_once_with(workspace_id=WS_ID)
