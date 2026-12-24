"""Unit tests for Dalton organization identity integration (Step 1).

Covers:
- ``ACCOUNT_CONTRACT == 6`` sentinel.
- Internal/admin members resolve to single org ``dalton-org`` with brand name;
  external members and single-user OSS mode resolve to ``NO_ORG`` (zero DB reads in OSS).
- Company system user (``system:dalton-company``) resolves to ``NO_ORG`` with zero DB reads.
- Removal ledger returns ``(phase, previous_tier)`` from one 5s fenced cache read:
  removed internal/admin returns suspended org (without querying roles),
  removed external returns ``NO_ORG`` (zero org info exposed).
- ``recheck=True`` bypasses both removal cache and role cache.
- Role DB / removal ledger errors yield ``Standing(None, None)``:
  ``admit()`` passes through, ``require_policy()`` / ``org_member()`` / ``member_of()`` raise 503,
  and ``serves_public_links()`` returns ``False``.
- Organization links: internal members open each other's links; external members get denied (404 path).
- Org Drive publish order: non-admin internal member may publish ``organization``-audience link;
  personal ``public`` publish still returns 403 ``admin_required``;
  shared Drive with ``public`` audience returns 403 ``shared_members_only`` first.
- Legacy org link echoed by ``offered()`` and stoppable (``is_shared=False``) by external owner.
- ``GET /users/me`` exposes ``organization`` for internal/admin and ``None`` for external/OSS;
  ``GET /api/v1/features`` omits kill-switched ``teams`` while internal effective flag is True.

All test doubles use ``unittest.mock.create_autospec``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from unittest.mock import create_autospec

from fastapi import HTTPException
import pytest

from src.config import features as config_features
from src.config.env import LOCAL_DEV_USER_ID
from src.dalton import access_tiers, org_identity
from src.dalton.auth import roles as roles_db
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database import member_removals as member_removals_db
from src.dalton.services import member_removal_state as removal_state
from src.server.app import users as users_app
from src.server.app.artifacts import records as artifact_records_app
from src.server.app.threads import sharing as threads_sharing
from src.server.database import artifacts as artifacts_db
from src.server.database.artifacts import Artifact
from src.server.database.drive.records import SHARED_BYTES_PREFIX
from src.server.models.conversation import ThreadShareRequest
from src.server.services import account, features as features_svc, membership, share_audience
from src.server.services.account_contract import ACCOUNT_CONTRACT, NO_ORG
from src.server.services.artifacts import snapshot as snapshot_svc
from src.server.services.shared_workspaces.access import Access
from src.server.utils import api as auth_api

INTERNAL_1 = "11111111-1111-4111-8111-111111111111"
INTERNAL_2 = "22222222-2222-4222-8222-222222222222"
ADMIN_1 = "33333333-3333-4333-8333-333333333333"
EXTERNAL_1 = "44444444-4444-4444-8444-444444444444"
SPACE_ID = "55555555-5555-4555-8555-555555555555"
WS_ID = "66666666-6666-4666-8666-666666666666"
ART_ID = "77777777-7777-4777-8777-777777777777"
THREAD_ID = "88888888-8888-4888-8888-888888888888"


pytestmark = pytest.mark.real_member_removal_ledger


@pytest.fixture(autouse=True)
def _reset_caches() -> None:
    removal_state.reset_member_removal_cache_for_test()
    access_tiers.invalidate_role_cache()


def _enable_multiuser(monkeypatch: pytest.MonkeyPatch, mode: str = "local", brand: str = "Everflow") -> None:
    monkeypatch.setattr(auth_api, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", mode)
    monkeypatch.setenv("BRAND_NAME", brand)


def _wire_roles(
    monkeypatch: pytest.MonkeyPatch,
    tiers: dict[str, str | None],
    *,
    removals: dict[str, tuple[str | None, str | None]] | None = None,
) -> tuple[Any, Any]:
    async def _removal(uid: str, *, conn: Any = None) -> tuple[str | None, str | None]:
        if removals and uid in removals:
            return removals[uid]
        return None, None

    async def _role(uid: str, *, conn: Any = None) -> tuple[Any, str, bool]:
        tier = tiers.get(uid)
        if tier in ("admin", "internal", "external"):
            return tier, f"{uid}@example.com", True
        if tier == "no_role":
            return None, f"{uid}@example.com", True
        return None, "", False

    removal_spy = create_autospec(member_removals_db.get_active_removal_state, side_effect=_removal)
    role_spy = create_autospec(roles_db.get_owner_tier_row, side_effect=_role)
    monkeypatch.setattr(member_removals_db, "get_active_removal_state", removal_spy)
    monkeypatch.setattr(roles_db, "get_owner_tier_row", role_spy)
    return removal_spy, role_spy


def test_account_contract_version_sentinel() -> None:
    assert ACCOUNT_CONTRACT == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["local", "supabase"])
async def test_member_tiers_map_to_single_org_or_no_org(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_multiuser(monkeypatch, mode=mode, brand="TestOrg")
    _wire_roles(
        monkeypatch,
        {
            ADMIN_1: "admin",
            INTERNAL_1: "internal",
            EXTERNAL_1: "external",
        },
    )

    assert org_identity.is_dalton_org_identity_active() is True
    assert membership.teams_door_open() is True

    adm = await account.read_standing(ADMIN_1)
    assert adm.account is not None and adm.account.org is not None
    assert adm.account.org.id == org_identity.DALTON_ORG_ID
    assert adm.account.org.name == "TestOrg"
    assert adm.account.org.suspended is False
    assert adm.account.org.admin is True
    assert adm.account.features.get("teams") is True
    assert adm.account.teams == ()

    internal = await account.read_standing(INTERNAL_1)
    assert internal.account is not None and internal.account.org is not None
    assert internal.account.org.id == org_identity.DALTON_ORG_ID
    assert internal.account.org.name == "TestOrg"
    assert internal.account.org.suspended is False
    assert internal.account.org.admin is False

    ext = await account.read_standing(EXTERNAL_1)
    assert ext.account is NO_ORG
    assert ext.account.org is None
    assert ext.suspended is False


@pytest.mark.asyncio
async def test_single_user_oss_mode_is_no_org_without_db_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(auth_api, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    removal_spy, role_spy = _wire_roles(monkeypatch, {INTERNAL_1: "internal"})

    assert org_identity.is_dalton_org_identity_active() is False
    assert membership.teams_door_open() is False

    standing = await account.read_standing(INTERNAL_1)
    assert standing.account is NO_ORG
    assert standing.account.org is None
    removal_spy.assert_not_awaited()
    role_spy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("system_id", [COMPANY_SYSTEM_USER_ID, LOCAL_DEV_USER_ID])
async def test_system_identities_run_work_without_db_reads(
    monkeypatch: pytest.MonkeyPatch, system_id: str
) -> None:
    _enable_multiuser(monkeypatch)
    removal_spy, role_spy = _wire_roles(monkeypatch, {})

    standing = await account.read_standing(system_id)
    assert standing.require_policy() is not None
    assert standing.account is NO_ORG
    assert standing.account.org is None
    assert standing.suspended is False
    removal_spy.assert_not_awaited()
    role_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_removed_members_branch_on_cached_previous_tier_without_role_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_multiuser(monkeypatch, brand="Acme")
    removal_spy, role_spy = _wire_roles(
        monkeypatch,
        {},
        removals={
            INTERNAL_1: ("sealed", "internal"),
            ADMIN_1: ("trashed", "admin"),
            EXTERNAL_1: ("sealed", "external"),
        },
    )

    # First read populates single removal cache with (phase, previous_tier)
    removed_int = await account.read_standing(INTERNAL_1)
    assert removed_int.account is not None and removed_int.account.org is not None
    assert removed_int.account.org.id == org_identity.DALTON_ORG_ID
    assert removed_int.account.org.name == "Acme"
    assert removed_int.account.org.suspended is True
    assert removed_int.account.org.admin is False
    assert removed_int.suspended is True

    # Second read hits the same 5s cache (still 1 DB call total for INTERNAL_1)
    removed_int_cached = await account.read_standing(INTERNAL_1)
    assert removed_int_cached.suspended is True
    assert await removal_state.get_user_active_removal_phase(INTERNAL_1) == "sealed"
    assert sum(1 for c in removal_spy.await_args_list if c.args[0] == INTERNAL_1) == 1

    removed_adm = await account.read_standing(ADMIN_1)
    assert removed_adm.account is not None and removed_adm.account.org is not None
    assert removed_adm.account.org.suspended is True
    assert removed_adm.account.org.admin is False

    removed_ext = await account.read_standing(EXTERNAL_1)
    assert removed_ext.account is NO_ORG
    assert removed_ext.account.org is None
    assert removed_ext.suspended is False

    role_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_recheck_bypasses_removal_and_role_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_multiuser(monkeypatch)
    removal_spy, role_spy = _wire_roles(monkeypatch, {INTERNAL_1: "internal"})

    await account.read_standing(INTERNAL_1)
    await account.read_standing(INTERNAL_1)
    assert removal_spy.await_count == 1
    assert role_spy.await_count == 1

    await account.read_standing(INTERNAL_1, recheck=True)
    assert removal_spy.await_count == 2
    assert role_spy.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_target", ["role_db", "removal_ledger"])
async def test_db_failure_semantics_unknown_standing(
    fail_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_multiuser(monkeypatch)
    if fail_target == "role_db":
        monkeypatch.setattr(
            member_removals_db,
            "get_active_removal_state",
            create_autospec(member_removals_db.get_active_removal_state, return_value=(None, None)),
        )
        monkeypatch.setattr(
            roles_db,
            "get_owner_tier_row",
            create_autospec(roles_db.get_owner_tier_row, side_effect=RuntimeError("db down")),
        )
    else:
        monkeypatch.setattr(
            member_removals_db,
            "get_active_removal_state",
            create_autospec(member_removals_db.get_active_removal_state, side_effect=RuntimeError("ledger down")),
        )
        monkeypatch.setattr(
            roles_db,
            "get_owner_tier_row",
            create_autospec(roles_db.get_owner_tier_row, return_value=("internal", "a@b.com", True)),
        )

    standing = await account.read_standing(INTERNAL_1)
    assert standing.account is None
    assert standing.sent is None
    assert standing.suspended is False

    # admit() allows through (pre-hook enforces 503 for removal ledger outages)
    await account.admit(INTERNAL_1)

    with pytest.raises(HTTPException) as exc_policy:
        await account.require_policy(INTERNAL_1)
    assert exc_policy.value.status_code == 503

    with pytest.raises(account.AccountUnknown):
        await account.member_of(INTERNAL_1)

    with pytest.raises(account.AccountUnknown):
        await features_svc.org_member(INTERNAL_1)

    if fail_target == "role_db":
        assert await account.serves_public_links(INTERNAL_1) is False


@pytest.mark.asyncio
async def test_org_links_admit_internal_peers_and_deny_external(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_multiuser(monkeypatch)
    _wire_roles(
        monkeypatch,
        {
            INTERNAL_1: "internal",
            INTERNAL_2: "internal",
            EXTERNAL_1: "external",
        },
    )

    assert await share_audience.admits_member(INTERNAL_2, INTERNAL_1) is True
    assert await share_audience.admits_member(EXTERNAL_1, INTERNAL_1) is False
    assert await share_audience.admits_member(INTERNAL_1, EXTERNAL_1) is False

    # Unauthenticated visitor gets 401 members_only prompt when door is open
    exc = share_audience.members_only()
    assert exc.status_code == 401
    assert exc.detail["type"] == share_audience.MEMBERS_ONLY


@pytest.mark.asyncio
async def test_legacy_org_link_echoed_and_stoppable_by_external_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_multiuser(monkeypatch)
    _wire_roles(monkeypatch, {EXTERNAL_1: "external"})
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, return_value="external"),
    )

    # Legacy org link still echoed by offered() for display
    assert await share_audience.offered(EXTERNAL_1, share_audience.ORGANIZATION) == [
        share_audience.PUBLIC,
        share_audience.ORGANIZATION,
    ]
    # Fresh link only offers public
    assert await share_audience.offered(EXTERNAL_1, share_audience.PUBLIC) == [
        share_audience.PUBLIC,
    ]

    thread = {
        "conversation_thread_id": THREAD_ID,
        "workspace_id": WS_ID,
        "user_id": EXTERNAL_1,
        "workspace_owner_id": EXTERNAL_1,
        "is_shared": True,
        "share_token": "tok-legacy",
        "share_permissions": {"audience": "organization", "allow_files": False},
    }
    from src.server.database import conversation as conversation_db

    monkeypatch.setattr(
        conversation_db,
        "get_thread_auth_meta",
        create_autospec(conversation_db.get_thread_auth_meta, return_value={"user_id": EXTERNAL_1}),
    )
    monkeypatch.setattr(
        auth_api, "require_thread_owner", create_autospec(auth_api.require_thread_owner, return_value=None)
    )
    monkeypatch.setattr(
        threads_sharing, "get_thread_by_id", create_autospec(threads_sharing.get_thread_by_id, return_value=thread)
    )

    async def _update(tid: str, **kwargs: Any) -> dict[str, Any]:
        return {**thread, **kwargs}

    monkeypatch.setattr(
        threads_sharing, "update_thread_sharing", create_autospec(threads_sharing.update_thread_sharing, side_effect=_update)
    )
    monkeypatch.setattr(
        threads_sharing, "_record_share_change", create_autospec(threads_sharing._record_share_change, return_value=None)
    )

    stopped = await threads_sharing.update_thread_share(
        THREAD_ID, ThreadShareRequest(is_shared=False), x_user_id=EXTERNAL_1
    )
    assert stopped.is_shared is False
    assert stopped.audiences == ["public", "organization"]


@pytest.mark.asyncio
async def test_org_drive_publish_order_requires_admin_only_for_public(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise publish, audience change, and keep_updated over FastAPI/ASGI without stubbing external guard."""
    import dataclasses

    from fastapi import FastAPI, Header
    from httpx import ASGITransport, AsyncClient

    from src.dalton import artifact_following
    from src.server.app import share_links as share_links_app
    from src.server.app.artifacts.models import ArtifactResponse
    from src.server.database.drive import spaces as drive_spaces_db
    from src.server.database.drive.records import Space

    _enable_multiuser(monkeypatch)
    monkeypatch.setenv("DALTON_ARTIFACT_PUBLISHING_ENABLED", "1")
    tiers = {INTERNAL_1: "internal", ADMIN_1: "admin", EXTERNAL_1: "external"}
    _wire_roles(monkeypatch, tiers)
    monkeypatch.setattr(
        share_links_app,
        "get_user_tier",
        create_autospec(
            share_links_app.get_user_tier,
            side_effect=lambda uid, *, conn=None: tiers.get(str(uid or ""), "external"),
        ),
    )
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(
            access_tiers.get_user_tier,
            side_effect=lambda uid, *, conn=None: tiers.get(str(uid or ""), "external"),
        ),
    )

    now = datetime.now(timezone.utc)
    drive_owner = f"{SHARED_BYTES_PREFIX}{SPACE_ID}"

    def _artifact(owner: str, audience: str, *, shared: bool = False, keep_updated: bool = False) -> Artifact:
        return Artifact(
            artifact_id=ART_ID,
            code="code-1",
            workspace_id=WS_ID,
            kind="drive_link" if owner == drive_owner else "file",
            path="memo.md",
            created_thread_id=None,
            bound_thread_id=None,
            keep_updated=keep_updated,
            latest_seq=1,
            shared_at=now if shared else None,
            files=None,
            revision=1,
            created_at=now,
            legacy_refused=None,
            loaded_files=(),
            left_out_files=(),
            kept_at=None,
            shared_seq=1 if shared else 0,
            audience=audience,
            audience_team_id=None,
            entry_id="entry-1" if owner == drive_owner else None,
            space_id=SPACE_ID if owner == drive_owner else None,
        )

    def _artifact_resp(art: Artifact) -> ArtifactResponse:
        return ArtifactResponse(
            artifact_id=art.artifact_id,
            kind="drive" if art.kind == "drive_link" else art.kind,
            code=art.code,
            url=f"/a/{art.code}",
            workspace_id=art.workspace_id,
            path=art.path,
            name="memo.md",
            shared=art.shared,
            shared_at=art.shared_at,
            revision=art.revision,
            keep_updated=art.keep_updated,
            kept=art.kept,
            latest_seq=art.latest_seq,
            shared_seq=art.shared_seq,
            bound_thread_id=None,
            open_comments=0,
            unread=0,
            comment_count=0,
            created_at=art.created_at,
            legacy_refused=None,
            audience=share_audience.link_audience(art.audience),
            audiences=["public", "organization"],
        )

    org_space = Space(
        space_id=SPACE_ID,
        kind="org",
        user_id=None,
        org_id=org_identity.DALTON_ORG_ID,
        team_id=None,
        name="Everflow",
        folder="org",
        created_at=now,
        purpose="files",
        manager=False,
    )
    monkeypatch.setattr(
        drive_spaces_db,
        "space_of_owner",
        create_autospec(drive_spaces_db.space_of_owner, return_value=org_space),
    )

    state: dict[str, Any] = {"artifact": _artifact(drive_owner, "organization"), "owner": drive_owner, "space": org_space}

    async def _reached(artifact_id: str, caller: str):
        return state["artifact"], Access(state["owner"]), state["space"]

    async def _publish(artifact: Artifact, **kwargs: Any):
        updated = dataclasses.replace(artifact, shared_at=now, shared_seq=1, keep_updated=bool(kwargs.get("keep_updated")))
        state["artifact"] = updated
        return artifacts_db.PublishResult(artifact=updated, seq=1, cut=True, shared_now=True)

    async def _set_keep(user_id: str, artifact_id: str, keep_updated: bool, shown: Any = None):
        updated = dataclasses.replace(state["artifact"], keep_updated=keep_updated)
        state["artifact"] = updated
        return updated

    monkeypatch.setattr(artifact_records_app, "reached_link", create_autospec(artifact_records_app.reached_link, side_effect=_reached))
    monkeypatch.setattr(artifact_records_app, "refuse_link_change", create_autospec(artifact_records_app.refuse_link_change, return_value=None))
    monkeypatch.setattr(snapshot_svc, "publish", create_autospec(snapshot_svc.publish, side_effect=_publish))
    monkeypatch.setattr(
        artifacts_db,
        "get_version",
        create_autospec(
            artifacts_db.get_version,
            return_value={
                "seq": 1,
                "entry_path": "memo.md",
                "origin": "owner",
                "title": "Memo",
                "label": None,
                "byte_len": 10,
                "published_at": now,
            },
        ),
    )
    monkeypatch.setattr(artifacts_db, "set_keep_updated", create_autospec(artifacts_db.set_keep_updated, side_effect=_set_keep))
    monkeypatch.setattr(
        artifact_records_app,
        "_response",
        create_autospec(artifact_records_app._response, side_effect=lambda art, *_a, **_kw: _artifact_resp(art)),
    )
    monkeypatch.setattr(
        artifact_records_app,
        "_changed",
        create_autospec(artifact_records_app._changed, side_effect=lambda _u, art, *_a, **_kw: _artifact_resp(art)),
    )
    from src.dalton.monitors import shared_documents as shared_docs_mod

    monkeypatch.setattr(
        shared_docs_mod,
        "refuse_keep_updated_if_managed_by_shared_document",
        create_autospec(shared_docs_mod.refuse_keep_updated_if_managed_by_shared_document, return_value=None),
    )
    from src.server.services.artifacts import drive_links as drive_links_svc

    monkeypatch.setattr(drive_links_svc, "follow_change", create_autospec(drive_links_svc.follow_change, return_value=None))

    app = FastAPI()
    app.include_router(artifact_records_app.router, prefix="/api/v1/artifacts")

    async def _test_user_id(x_test_user: str = Header(...)) -> str:
        return x_test_user

    app.dependency_overrides[auth_api.get_current_user_id] = _test_user_id

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1) External member: publish org -> 403, publish public -> 403
        state.update(artifact=_artifact(drive_owner, "organization"), owner=drive_owner, space=org_space)
        r_ext_org = await client.post(
            f"/api/v1/artifacts/{ART_ID}/publish", json={"files": ["memo.md"]}, headers={"x-test-user": EXTERNAL_1}
        )
        assert r_ext_org.status_code == 403
        state.update(artifact=_artifact(EXTERNAL_1, "public"), owner=EXTERNAL_1, space=None)
        r_ext_pub = await client.post(
            f"/api/v1/artifacts/{ART_ID}/publish", json={"files": ["memo.md"]}, headers={"x-test-user": EXTERNAL_1}
        )
        assert r_ext_pub.status_code == 403

        # 2) Internal member: publish org Drive file -> 200
        state.update(artifact=_artifact(drive_owner, "organization"), owner=drive_owner, space=org_space)
        r_int_org = await client.post(
            f"/api/v1/artifacts/{ART_ID}/publish", json={"files": ["memo.md"]}, headers={"x-test-user": INTERNAL_1}
        )
        assert r_int_org.status_code == 200
        assert r_int_org.json()["artifact"]["audience"] == "organization"

        # 3) Internal member: switch org link -> public -> 403
        r_org_to_pub = await client.put(
            f"/api/v1/artifacts/{ART_ID}/audience", json={"audience": "public"}, headers={"x-test-user": INTERNAL_1}
        )
        assert r_org_to_pub.status_code == 403

        # 4) Internal member: toggle keep_updated on/off on org link -> 200
        r_keep_on = await client.patch(
            f"/api/v1/artifacts/{ART_ID}", json={"keep_updated": True}, headers={"x-test-user": INTERNAL_1}
        )
        assert r_keep_on.status_code == 200 and r_keep_on.json()["keep_updated"] is True
        async def _get_ws(_id: str) -> dict[str, Any]:
            return {"workspace_id": WS_ID}

        ws_loader = create_autospec(_get_ws, side_effect=_get_ws)
        assert (
            await artifact_following.allow_auto_update_artifact(
                state["artifact"], workspace_id=WS_ID, owner_id=INTERNAL_1, get_workspace=ws_loader
            )
            is True
        )
        r_keep_off = await client.patch(
            f"/api/v1/artifacts/{ART_ID}", json={"keep_updated": False}, headers={"x-test-user": INTERNAL_1}
        )
        assert r_keep_off.status_code == 200 and r_keep_off.json()["keep_updated"] is False

        # 5) Shared Drive with audience='public' -> 403 shared_members_only before admin check
        state.update(artifact=_artifact(drive_owner, "public"), owner=drive_owner, space=org_space)
        r_drive_pub = await client.post(
            f"/api/v1/artifacts/{ART_ID}/publish", json={"files": ["memo.md"]}, headers={"x-test-user": INTERNAL_1}
        )
        assert r_drive_pub.status_code == 403
        assert r_drive_pub.json()["detail"]["type"] == share_audience.SHARED_MEMBERS_ONLY

        # 6) Internal member: publish personal public file -> 403 admin_required
        state.update(artifact=_artifact(INTERNAL_1, "public"), owner=INTERNAL_1, space=None)
        r_int_pub = await client.post(
            f"/api/v1/artifacts/{ART_ID}/publish", json={"files": ["memo.md"]}, headers={"x-test-user": INTERNAL_1}
        )
        assert r_int_pub.status_code == 403
        assert r_int_pub.json()["detail"]["code"] == "admin_required"

        # 7) Internal member: enable keep_updated on shared public link -> 403; background helper skips it
        state.update(artifact=_artifact(INTERNAL_1, "public", shared=True, keep_updated=True), owner=INTERNAL_1, space=None)
        r_pub_keep = await client.patch(
            f"/api/v1/artifacts/{ART_ID}", json={"keep_updated": True}, headers={"x-test-user": INTERNAL_1}
        )
        assert r_pub_keep.status_code == 403
        assert r_pub_keep.json()["detail"]["code"] == "admin_required"
        assert (
            await artifact_following.allow_auto_update_artifact(
                state["artifact"], workspace_id=WS_ID, owner_id=INTERNAL_1, get_workspace=ws_loader
            )
            is False
        )


@pytest.mark.asyncio
async def test_users_me_and_features_endpoint_shapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_multiuser(monkeypatch, brand="AcmeCorp")
    _wire_roles(monkeypatch, {INTERNAL_1: "internal", EXTERNAL_1: "external"})

    async def _get_user(uid: str) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        return {
            "user": {
                "user_id": uid,
                "email": f"{uid}@example.com",
                "name": uid,
                "onboarding_completed": True,
                "created_at": now,
                "updated_at": now,
            },
            "preferences": None,
        }

    monkeypatch.setattr(
        users_app,
        "get_user_with_preferences",
        create_autospec(users_app.get_user_with_preferences, side_effect=_get_user),
    )
    monkeypatch.setattr(
        features_svc,
        "read_feature_overrides",
        create_autospec(features_svc.read_feature_overrides, return_value={}),
    )

    me_int = await users_app.get_current_user(user_id=INTERNAL_1, refresh_tier=False)
    assert me_int.user.organization is not None
    assert me_int.user.organization.id == org_identity.DALTON_ORG_ID
    assert me_int.user.organization.name == "AcmeCorp"
    assert me_int.user.organization.suspended is False

    me_ext = await users_app.get_current_user(user_id=EXTERNAL_1, refresh_tier=False)
    assert me_ext.user.organization is None

    # /api/v1/features omits teams because YAML enabled=false, while internal effective flag is True
    flags_int = await features_svc.effective_flags_for_user(INTERNAL_1)
    assert flags_int["teams"] is True
    listed_int = await features_svc.list_user_features(INTERNAL_1)
    assert all(f.key != "teams" for f in listed_int)
    assert config_features.system_flag("teams").enabled is False

    flags_ext = await features_svc.effective_flags_for_user(EXTERNAL_1)
    assert flags_ext["teams"] is False
