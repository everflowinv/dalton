"""Unit tests for Dalton company knowledge base compatibility (lane 856)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any
from unittest.mock import create_autospec

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.config import features as config_features
from src.config.features import feature_catalog, knows_kb, system_flag
from src.config.models import FeatureFlagOverride, InfrastructureConfig
from src.dalton import access_tiers, org_identity
from src.dalton.auth import roles as roles_db
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database import member_removals as member_removals_db
from src.dalton.services import company_knowledge
from src.dalton.services import member_removal_state as removal_state
from src.dalton.services.personal_integration_guard import (
    PERSONAL_INTEGRATION_NOT_PUBLISHABLE_CODE,
    PERSONAL_INTEGRATION_NOT_PUBLISHABLE_MESSAGE,
)
from src.server.app import knowledge as knowledge_app
from src.server.app import org_catalog as org_catalog_app
from src.server.database.drive.records import DriveError, Space
from src.server.dependencies.principal import Principal, get_principal
from src.server.services import features as features_svc
from src.server.services.account_contract import Account, Org
from src.server.services.drive import access as drive_access
from src.server.services.drive import knowledge as drive_knowledge
from src.server.services.org_catalog import rights as org_catalog_rights
from src.server.services.shared_workspaces.access import Access
from src.server.services.user_skills.audience import shipped_skill_needs, skill_audience

pytestmark = pytest.mark.real_member_removal_ledger

INTERNAL_1 = "11111111-1111-4111-8111-111111111111"
INTERNAL_2 = "22222222-2222-4222-8222-222222222222"
ADMIN_1 = "33333333-3333-4333-8333-333333333333"
EXTERNAL_1 = "44444444-4444-4444-8444-444444444444"
SPACE_KB = "55555555-5555-4555-8555-555555555555"
SPACE_ORG = "66666666-6666-4666-8666-666666666666"
THREAD_1 = "77777777-7777-4777-8777-777777777777"
THREAD_SRC = "88888888-8888-4888-8888-888888888888"


@pytest.fixture(autouse=True)
def _reset_caches() -> None:
    removal_state.reset_member_removal_cache_for_test()
    access_tiers.invalidate_role_cache()


def _enable_multiuser(monkeypatch: pytest.MonkeyPatch, mode: str = "local") -> None:
    monkeypatch.setenv("DALTON_AUTH_MODE", mode)
    monkeypatch.setenv("BRAND_NAME", "AcmeOrg")


def _wire_roles(monkeypatch: pytest.MonkeyPatch, tiers: dict[str, str]) -> None:
    async def _removal(_uid: str, *, conn: Any = None) -> tuple[str | None, str | None]:
        return None, None

    async def _role(uid: str, *, conn: Any = None) -> tuple[Any, str, bool]:
        tier = tiers.get(uid)
        if tier in ("admin", "internal", "external"):
            return tier, f"{uid}@example.com", True
        return None, "", False

    monkeypatch.setattr(
        member_removals_db,
        "get_active_removal_state",
        create_autospec(member_removals_db.get_active_removal_state, side_effect=_removal),
    )
    monkeypatch.setattr(
        roles_db,
        "get_owner_tier_row",
        create_autospec(roles_db.get_owner_tier_row, side_effect=_role),
    )


def _kb_space() -> Space:
    return Space(
        space_id=SPACE_KB,
        kind="org",
        user_id=None,
        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        org_id=org_identity.DALTON_ORG_ID,
        name="AcmeOrg",
        folder="kb-org",
        purpose="knowledge",
    )


def _org_space() -> Space:
    return Space(
        space_id=SPACE_ORG,
        kind="org",
        user_id=None,
        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        org_id=org_identity.DALTON_ORG_ID,
        name="AcmeOrg",
        folder="org",
        purpose="files",
    )


def _member(*, admin: bool = False) -> features_svc.Member:
    org = Org(id=org_identity.DALTON_ORG_ID, name="AcmeOrg", suspended=False, admin=admin)
    account = Account(
        org=org,
        features=MappingProxyType({"teams": True, "org_library": True}),
        teams=(),
    )
    from src.server.services.policy import ALLOW_ALL

    return features_svc.Member(account=account, org=org, policy=ALLOW_ALL)


def test_org_catalog_feature_is_separate_and_off_by_default() -> None:
    catalog = feature_catalog()
    spec = catalog["org_catalog"]
    assert spec.enabled is False
    assert spec.requires == ("org_library",)
    assert spec.gate == catalog["org_library"].gate
    assert org_catalog_rights.FEATURE == "org_catalog"
    assert system_flag("org_catalog").enabled is False

    needs = shipped_skill_needs()
    assert needs["org-catalog"].features == frozenset({"org_catalog"})
    assert needs["org-admin"].features == frozenset({"org_catalog"})
    assert needs["knowledge-base"].features == frozenset({"org_library", "drive"})


@pytest.mark.asyncio
async def test_org_standing_grants_org_library_only_to_internal_and_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_multiuser(monkeypatch)
    _wire_roles(
        monkeypatch,
        {ADMIN_1: "admin", INTERNAL_1: "internal", EXTERNAL_1: "external"},
    )
    cfg = InfrastructureConfig(
        features={
            "teams": FeatureFlagOverride(enabled=False),
            "drive": FeatureFlagOverride(enabled=False),
        }
    )
    monkeypatch.setattr(config_features, "get_infrastructure_config", lambda: cfg)
    monkeypatch.setattr(
        features_svc,
        "read_feature_overrides",
        create_autospec(features_svc.read_feature_overrides, return_value={}),
    )

    assert system_flag("teams").enabled is False
    assert system_flag("org_library").enabled is True
    assert system_flag("org_catalog").enabled is False

    flags_admin = await features_svc.effective_flags_for_user(ADMIN_1)
    flags_int = await features_svc.effective_flags_for_user(INTERNAL_1)
    flags_ext = await features_svc.effective_flags_for_user(EXTERNAL_1)
    flags_sys = await features_svc.effective_flags_for_user(COMPANY_SYSTEM_USER_ID)

    assert flags_admin["org_library"] is True
    assert flags_admin["org_catalog"] is False
    assert knows_kb(flags_admin) is False  # Drive is off.
    assert flags_int["org_library"] is True
    assert flags_ext["org_library"] is False
    assert flags_sys["org_library"] is False


@pytest.mark.asyncio
async def test_single_user_oss_keeps_org_library_and_kb_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    cfg = InfrastructureConfig(
        features={
            "teams": FeatureFlagOverride(enabled=False),
            "drive": FeatureFlagOverride(enabled=True),
        }
    )
    monkeypatch.setattr(config_features, "get_infrastructure_config", lambda: cfg)
    monkeypatch.setattr(
        features_svc,
        "read_feature_overrides",
        create_autospec(features_svc.read_feature_overrides, return_value={}),
    )

    assert system_flag("org_library").enabled is False
    flags = await features_svc.effective_flags_for_user(INTERNAL_1)
    assert flags["org_library"] is False
    assert knows_kb(flags) is False


def test_knowledge_and_org_catalog_routes_return_404_when_drive_off_or_catalog_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_multiuser(monkeypatch)
    _wire_roles(monkeypatch, {INTERNAL_1: "internal", ADMIN_1: "admin"})
    cfg = InfrastructureConfig(
        features={
            "teams": FeatureFlagOverride(enabled=False),
            "drive": FeatureFlagOverride(enabled=False),
        }
    )
    monkeypatch.setattr(config_features, "get_infrastructure_config", lambda: cfg)
    monkeypatch.setattr(
        features_svc,
        "read_feature_overrides",
        create_autospec(features_svc.read_feature_overrides, return_value={}),
    )

    app = FastAPI()
    app.include_router(knowledge_app.router)
    app.include_router(org_catalog_app.router)
    principal = Principal(
        user_id=INTERNAL_1,
        auth="session",
        scopes=frozenset({"drive:read", "drive:write", "workspace:read", "workspace:write"}),
    )
    app.dependency_overrides[get_principal] = lambda: principal

    client = TestClient(app)
    assert client.get("/api/v1/knowledge/kb-org/entries").status_code == 404
    assert client.get("/api/v1/org-catalog/items").status_code == 404


def test_org_admin_manages_kb_org_and_org_files() -> None:
    kb = _kb_space()
    org = _org_space()

    admin_kb = drive_access.reached(kb, ADMIN_1, _member(admin=True))
    int_kb = drive_access.reached(kb, INTERNAL_1, _member(admin=False))
    admin_org = drive_access.reached(org, ADMIN_1, _member(admin=True))
    int_org = drive_access.reached(org, INTERNAL_1, _member(admin=False))

    assert admin_kb is not None and admin_kb.manager is True
    assert int_kb is not None and int_kb.manager is False
    assert admin_org is not None and admin_org.manager is True
    assert int_org is not None and int_org.manager is False

    drive_access.managing(admin_kb)
    drive_access.managing(admin_org)
    with pytest.raises(DriveError) as exc_info:
        drive_access.managing(int_org)
    assert exc_info.value.code == "forbidden"
    assert "organization admins" in exc_info.value.message.lower()

    assert drive_knowledge.may_change(admin_kb, ADMIN_1, INTERNAL_1) is True
    assert drive_knowledge.may_change(int_kb, INTERNAL_2, INTERNAL_1) is False
    assert drive_knowledge.may_change(int_kb, INTERNAL_1, INTERNAL_1) is True


@pytest.mark.asyncio
async def test_org_skills_table_excludes_org_catalog_and_org_admin_when_org_catalog_off() -> None:
    flags = {"org_library": True, "drive": True, "org_catalog": False}
    audience = await skill_audience(ADMIN_1, flags=flags)
    needs = shipped_skill_needs()
    assert audience.admits(needs["org-catalog"]) is False
    assert audience.admits(needs["org-admin"]) is False
    assert audience.admits(needs["knowledge-base"]) is True


@pytest.mark.asyncio
async def test_thread_publish_allows_owner_and_creator_and_refuses_other_colleague(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        company_knowledge,
        "is_thread_or_shown_source_personal_private",
        create_autospec(
            company_knowledge.is_thread_or_shown_source_personal_private,
            return_value=False,
        ),
    )
    reached = Access(owner_id=INTERNAL_1, multi_sender=True)
    thread = {"workspace_owner_id": INTERNAL_1, "user_id": INTERNAL_2}

    await company_knowledge.require_thread_publishable(INTERNAL_1, reached, THREAD_1, thread)
    await company_knowledge.require_thread_publishable(INTERNAL_2, reached, THREAD_1, thread)

    with pytest.raises(DriveError) as exc_info:
        await company_knowledge.require_thread_publishable(ADMIN_1, reached, THREAD_1, thread)
    assert exc_info.value.code == "forbidden"
    assert exc_info.value.details.get("code") == company_knowledge.THREAD_PUBLISH_OWNER_OR_CREATOR_CODE

    # is_shared=True does not bypass the owner/creator check.
    from src.server.services.shared_workspaces.access import SharedAccess

    shared_reached = Access(
        owner_id=INTERNAL_1,
        shared=create_autospec(SharedAccess, instance=True),
    )
    with pytest.raises(DriveError) as exc_shared:
        await company_knowledge.require_thread_publishable(
            ADMIN_1, shared_reached, THREAD_1, thread
        )
    assert exc_shared.value.code == "forbidden"
    assert exc_shared.value.details.get("code") == company_knowledge.THREAD_PUBLISH_OWNER_OR_CREATOR_CODE


@pytest.mark.asyncio
async def test_thread_publish_refuses_personal_private_thread_and_fork_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _priv(tid: str, *, meta: Any = None, conn: Any = None) -> bool:
        return tid == THREAD_SRC

    monkeypatch.setattr(
        company_knowledge,
        "is_thread_personal_private",
        create_autospec(company_knowledge.is_thread_personal_private, side_effect=_priv),
    )
    monkeypatch.setattr(
        company_knowledge,
        "shown_borrowed_thread_ids",
        create_autospec(company_knowledge.shown_borrowed_thread_ids, return_value=[THREAD_SRC]),
    )
    reached = Access(owner_id=INTERNAL_1)
    thread = {"workspace_owner_id": INTERNAL_1, "user_id": INTERNAL_1, "metadata": {"fork": {}}}

    with pytest.raises(DriveError) as exc_info:
        await company_knowledge.require_thread_publishable(INTERNAL_1, reached, THREAD_1, thread)
    assert exc_info.value.code == "forbidden"
    assert exc_info.value.message == PERSONAL_INTEGRATION_NOT_PUBLISHABLE_MESSAGE
    assert exc_info.value.details.get("code") == PERSONAL_INTEGRATION_NOT_PUBLISHABLE_CODE


def test_commit_time_held_thread_check_refuses_personal_private_and_non_owner() -> None:
    with pytest.raises(DriveError) as exc_info:
        company_knowledge.check_held_threads_publishable(
            {
                THREAD_1: {
                    "personal_private": False,
                    "workspace_owner_id": INTERNAL_1,
                    "creator_id": INTERNAL_1,
                },
                THREAD_SRC: {"personal_private": True},
            },
            INTERNAL_1,
            THREAD_1,
            [THREAD_1, THREAD_SRC],
        )
    assert exc_info.value.code == "forbidden"
    assert exc_info.value.message == PERSONAL_INTEGRATION_NOT_PUBLISHABLE_MESSAGE

    with pytest.raises(DriveError) as exc_role:
        company_knowledge.check_held_threads_publishable(
            {
                THREAD_1: {
                    "personal_private": False,
                    "workspace_owner_id": INTERNAL_1,
                    "creator_id": INTERNAL_2,
                },
            },
            ADMIN_1,
            THREAD_1,
            [THREAD_1],
        )
    assert exc_role.value.code == "forbidden"
    assert exc_role.value.details.get("code") == company_knowledge.THREAD_PUBLISH_OWNER_OR_CREATOR_CODE
