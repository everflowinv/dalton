"""Colleague workspace skills listing: owner config, visitor MCP audience."""

from __future__ import annotations

from typing import Any
from unittest.mock import create_autospec

import pytest

from harness.config.plugins import SkillNeeds
from src.server.app import skills as skills_app
from src.server.database.account_disables import AccountDisables
from src.server.services.org_catalog.delivery import NO_CATALOG
from src.server.services.user_skills import Audience
from src.server.services.user_skills import listing as skills_listing

# DALTON-HOOK(wakeups): listings read the reader's feature flags; no prefs database here
pytestmark = pytest.mark.usefixtures("deployment_feature_gate")



@pytest.mark.asyncio
async def test_colleague_workspace_skills_reads_owner_config_and_filters_audience_by_visitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Workspace skill settings follow the owner; platform MCP audience follows the visitor."""
    owner_id = "owner-1"
    visitor_id = "visitor-2"
    workspace_id = "ws-colleague"

    recorded_calls: dict[str, list[Any]] = {
        "skill_audience": [],
        "disabled_builtins": [],
        "overrides": [],
        "bundle_state": [],
        "account_disables": [],
        "disabled_servers": [],
        "user_skills": [],
    }

    async def _fake_require_workspace_access(
        ws_id: str, uid: str, *, channel: str, need: str
    ) -> dict[str, Any]:
        assert ws_id == workspace_id
        assert uid == visitor_id
        assert need == "read"
        return {"workspace_id": ws_id, "user_id": owner_id}

    async def _fake_skill_audience(
        owner_id_arg: str | None,
        *,
        flags: Any = None,
        shared: Any = None,
        sender: str | None = None,
        access: Any = None,
        disabled_servers: Any = None,
    ) -> Audience:
        recorded_calls["disabled_servers"].append(disabled_servers)
        recorded_calls["skill_audience"].append(owner_id_arg)
        return Audience(
            needs={
                "internal-only-skill": SkillNeeds(servers=frozenset({"internal-srv"})),
            },
            servers_without=(
                frozenset({"internal-srv"}) if owner_id_arg == visitor_id else frozenset()
            ),
        )

    async def _fake_disabled_builtins(uid: str) -> set[str]:
        recorded_calls["disabled_builtins"].append(uid)
        return {"owner-disabled-skill"} if uid == owner_id else set()

    async def _fake_overrides(uid: str) -> dict[str, str]:
        recorded_calls["overrides"].append(uid)
        return {"shared-platform-skill": "owner-cmd"} if uid == owner_id else {}

    visitor_disables = AccountDisables(bundles=frozenset(), servers=frozenset({"scrape"}))

    async def _fake_account_disables(uid: str) -> AccountDisables:
        recorded_calls["account_disables"].append(uid)
        return visitor_disables

    async def _fake_bundle_state(uid: str) -> skills_listing.BundleState:
        recorded_calls["bundle_state"].append(uid)
        return skills_listing.BundleState(
            owners={}, disables=AccountDisables(bundles=frozenset(), servers=frozenset())
        )

    async def _fake_ws_exclusions(ws_id: str) -> tuple[set[str], frozenset[str]]:
        assert ws_id == workspace_id
        return set(), frozenset()

    async def _fake_list_user_skills(uid: str, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        recorded_calls["user_skills"].append((uid, workspace_id))
        if uid == owner_id and workspace_id is None:
            return [
                {
                    "name": "owner-custom-skill",
                    "description": "Owner skill",
                    "command": None,
                    "enabled": True,
                    "confirmed": True,
                    "plugin_id": None,
                    "plugin_name": None,
                    "plugin_enabled": None,
                    "workspace_id": None,
                }
            ]
        return []

    async def _fake_list_enabled_user_skills(uid: str) -> list[dict[str, Any]]:
        return await _fake_list_user_skills(uid, workspace_id=None)

    platform_entries = [
        {"name": "shared-platform-skill", "description": "Visible to all", "command": None, "tool_count": 0},
        {"name": "internal-only-skill", "description": "Withheld from visitor", "command": None, "tool_count": 0},
        {"name": "owner-disabled-skill", "description": "Disabled by owner", "command": None, "tool_count": 0},
    ]

    from src.dalton import sharing

    monkeypatch.setattr(
        sharing,
        "require_workspace_access",
        create_autospec(sharing.require_workspace_access, side_effect=_fake_require_workspace_access),
    )
    monkeypatch.setattr(
        skills_listing,
        "skill_audience",
        create_autospec(skills_listing.skill_audience, side_effect=_fake_skill_audience),
    )
    monkeypatch.setattr(
        skills_listing,
        "list_skills",
        create_autospec(skills_listing.list_skills, side_effect=lambda *a, **k: list(platform_entries)),
    )
    monkeypatch.setattr(
        skills_listing,
        "get_disabled_builtin_skills",
        create_autospec(skills_listing.get_disabled_builtin_skills, side_effect=_fake_disabled_builtins),
    )
    monkeypatch.setattr(
        skills_listing,
        "get_skill_command_overrides",
        create_autospec(skills_listing.get_skill_command_overrides, side_effect=_fake_overrides),
    )
    monkeypatch.setattr(
        skills_listing,
        "bundle_state",
        create_autospec(skills_listing.bundle_state, side_effect=_fake_bundle_state),
    )
    monkeypatch.setattr(
        skills_listing,
        "list_account_disables",
        create_autospec(skills_listing.list_account_disables, side_effect=_fake_account_disables),
    )
    import src.server.database.account_disables as account_disables_db

    monkeypatch.setattr(
        account_disables_db,
        "list_account_disables",
        create_autospec(account_disables_db.list_account_disables, side_effect=_fake_account_disables),
    )
    monkeypatch.setattr(
        skills_listing,
        "workspace_skill_exclusions",
        create_autospec(skills_listing.workspace_skill_exclusions, side_effect=_fake_ws_exclusions),
    )
    monkeypatch.setattr(
        skills_listing,
        "list_user_skills",
        create_autospec(skills_listing.list_user_skills, side_effect=_fake_list_user_skills),
    )
    monkeypatch.setattr(
        skills_listing,
        "list_enabled_user_skills",
        create_autospec(skills_listing.list_enabled_user_skills, side_effect=_fake_list_enabled_user_skills),
    )
    monkeypatch.setattr(
        skills_listing,
        "catalog_delivery",
        create_autospec(skills_listing.catalog_delivery, return_value=NO_CATALOG),
    )

    # 1. Enabled-only listing: visitor audience hides internal-only-skill; owner disables hide owner-disabled-skill
    enabled_res = await skills_app.get_skills(
        user_id=visitor_id,
        include_disabled=False,
        workspace_id=workspace_id,
        all_scopes=False,
    )
    enabled_by_name = {s.name: s for s in enabled_res["skills"]}
    assert set(enabled_by_name) == {"shared-platform-skill", "owner-custom-skill"}
    assert enabled_by_name["shared-platform-skill"].command == "owner-cmd"

    # 2. Management view (include_disabled=True): still hides visitor-withheld skill, shows owner-disabled skill
    all_res = await skills_app.get_skills(
        user_id=visitor_id,
        include_disabled=True,
        workspace_id=workspace_id,
        all_scopes=False,
    )
    all_by_name = {s.name: s for s in all_res["skills"]}
    assert "internal-only-skill" not in all_by_name
    assert set(all_by_name) == {
        "shared-platform-skill",
        "owner-disabled-skill",
        "owner-custom-skill",
    }
    assert all_by_name["owner-disabled-skill"].enabled is False
    assert all_by_name["owner-disabled-skill"].disabled_scope == "user"

    # Verify exact identity split: audience checked with visitor_id, settings read with owner_id
    assert recorded_calls["skill_audience"] == [visitor_id, visitor_id]
    assert recorded_calls["disabled_builtins"] == [owner_id, owner_id]
    assert recorded_calls["overrides"] == [owner_id, owner_id]
    assert recorded_calls["bundle_state"] == [owner_id, owner_id]
    # MCP availability uses the visitor's own account disables, not the owner's
    assert recorded_calls["account_disables"] == [visitor_id, visitor_id]
    assert all("scrape" in set(off or ()) for off in recorded_calls["disabled_servers"])
    assert all(uid == owner_id for uid, _ws in recorded_calls["user_skills"])
