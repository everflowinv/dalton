"""Unit tests for ``/api/v1/dalton/team-skills`` API, auth guards, and preview gating."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.dalton.app import team_skills_router as mod
from src.dalton.database.team_skills import TeamSkillNameExists
from src.dalton.deployment_credentials import auth as dep_auth
from src.dalton.team_skills.storage import wrap_single_skill_md
from src.server.app import skills as skills_app
from src.server.services.user_skills.validate import validate_skill_archive
from src.server.utils.api import get_current_user_id


def _make_app(
    *,
    reader_user_id: str = "member-1",
    override_admin: bool = False,
    admin_user_id: str = "admin-1",
) -> FastAPI:
    app = FastAPI()
    app.include_router(mod.router)
    app.dependency_overrides[get_current_user_id] = lambda: reader_user_id
    if override_admin:
        app.dependency_overrides[dep_auth.require_deployment_admin_session] = lambda: admin_user_id
    return app


def _skill_md(name: str = "team-helper", desc: str = "Helps the team") -> bytes:
    return f"---\nname: {name}\ndescription: {desc}\n---\n\n# {name}\n\nBody.\n".encode("utf-8")


def test_list_team_skills_allows_any_authenticated_user_and_reuses_offered_platform_skills() -> None:
    app = _make_app(reader_user_id="external-1")
    team_row = {
        "team_skill_id": "11111111-1111-1111-1111-111111111111",
        "name": "team-helper",
        "description": "Helps the team",
        "content_hash": f"sha256:{'a' * 64}",
        "archive_key": None,
        "archive_bytes": 120,
        "file_count": 1,
        "uploaded_by": "admin-1",
        "created_at": "2026-12-21T00:00:00+00:00",
        "updated_at": "2026-12-21T00:00:00+00:00",
    }
    builtins = [
        {"name": "builtin-one", "description": "Built-in", "command": "builtin-one"},
    ]
    mock_builtins = create_autospec(mod.offered_platform_skills, return_value=builtins)
    with (
        patch.object(mod, "list_team_skills", create_autospec(mod.list_team_skills, return_value=[team_row])),
        patch.object(mod, "offered_platform_skills", mock_builtins),
        patch.object(
            mod.skill_archive_storage,
            "is_configured",
            create_autospec(mod.skill_archive_storage.is_configured, return_value=False),
        ),
    ):
        resp = TestClient(app).get("/api/v1/dalton/team-skills")

    assert resp.status_code == 200
    body = resp.json()
    assert [s["name"] for s in body["team_skills"]] == ["team-helper"]
    assert body["team_skills"][0]["origin"] == "org"
    assert [b["name"] for b in body["builtin_skills"]] == ["builtin-one"]
    assert body["builtin_skills"][0]["readonly"] is True
    assert body["limits"]["max_upload_bytes"] > 0
    assert body["limits"]["max_stored_bytes"] is not None
    mock_builtins.assert_awaited_once_with("external-1")


@pytest.mark.parametrize(
    "headers,mode,role,expected_code",
    [
        ({"X-Service-Token": "svc-secret"}, "local", "admin", "session_auth_required"),
        ({"Authorization": "Bearer lac1_fake_cli_token"}, "local", "admin", "session_auth_required"),
        ({"Authorization": "Bearer la_pat_fake"}, "local", "admin", "session_auth_required"),
        ({}, "oss", "admin", "login_mode_required"),
        ({}, "supabase", "internal", "admin_required"),
        ({}, "supabase", "external", "admin_required"),
    ],
)
def test_write_endpoints_enforce_admin_web_session_guard(
    headers: dict[str, str],
    mode: str,
    role: str,
    expected_code: str,
) -> None:
    app = _make_app(override_admin=False)
    fake_resolved = SimpleNamespace(user_id="u-1")

    def _is_pat(token: str) -> bool:
        return token.startswith("la_pat_")

    with (
        patch.object(dep_auth, "get_dalton_auth_mode", create_autospec(dep_auth.get_dalton_auth_mode, return_value=mode)),
        patch.object(dep_auth, "verify_dalton_bearer", create_autospec(dep_auth.verify_dalton_bearer, return_value=fake_resolved)),
        patch.object(dep_auth, "is_catalog_admin_async", create_autospec(dep_auth.is_catalog_admin_async, return_value=(role == "admin"))),
        patch.object(dep_auth, "admit_caller", create_autospec(dep_auth.admit_caller, return_value=None)),
        patch.object(dep_auth.pats, "is_pat", create_autospec(dep_auth.pats.is_pat, side_effect=_is_pat)),
    ):
        client = TestClient(app)
        post_resp = client.post(
            "/api/v1/dalton/team-skills",
            headers=headers,
            files={"file": ("SKILL.md", _skill_md(), "text/markdown")},
        )
        del_resp = client.delete("/api/v1/dalton/team-skills/team-helper", headers=headers)

    assert post_resp.status_code == 403
    assert post_resp.json()["detail"]["code"] == expected_code
    assert del_resp.status_code == 403
    assert del_resp.json()["detail"]["code"] == expected_code


def test_upload_single_md_and_zip_and_conflict_checks() -> None:
    app = _make_app(override_admin=True, admin_user_id="admin-1")
    stored_rows: dict[str, dict[str, Any]] = {}

    async def _fake_insert(
        *,
        team_skill_id: str,
        name: str,
        description: str,
        license: str | None,
        frontmatter: Mapping[str, Any],
        allowed_tools: list[str],
        content_hash: str,
        archive_key: str | None,
        archive_blob: bytes | None,
        archive_bytes: int,
        file_count: int,
        uploaded_by: str | None,
        conn: Any = None,
    ) -> dict[str, Any]:
        if name in stored_rows:
            raise TeamSkillNameExists(name)
        row = {
            "team_skill_id": team_skill_id,
            "name": name,
            "description": description,
            "license": license,
            "frontmatter": dict(frontmatter),
            "allowed_tools": list(allowed_tools),
            "content_hash": content_hash,
            "archive_key": archive_key,
            "archive_blob": archive_blob,
            "archive_bytes": archive_bytes,
            "file_count": file_count,
            "uploaded_by": uploaded_by,
            "created_at": "2026-12-21T00:00:00+00:00",
            "updated_at": "2026-12-21T00:00:00+00:00",
        }
        stored_rows[name] = row
        return row

    async def _fake_get(name: str, *, conn: Any = None) -> dict[str, Any] | None:
        return stored_rows.get(name)

    with (
        patch.object(mod, "reserved_skill_names", create_autospec(mod.reserved_skill_names, return_value=frozenset({"reserved-builtin"}))),
        patch.object(mod, "get_team_skill", create_autospec(mod.get_team_skill, side_effect=_fake_get)),
        patch.object(mod, "insert_team_skill", create_autospec(mod.insert_team_skill, side_effect=_fake_insert)),
        patch.object(mod.skill_archive_storage, "is_configured", create_autospec(mod.skill_archive_storage.is_configured, return_value=False)),
    ):
        client = TestClient(app)

        # Single SKILL.md upload succeeds
        r1 = client.post(
            "/api/v1/dalton/team-skills",
            files={"file": ("SKILL.md", _skill_md("team-md"), "text/markdown")},
        )
        assert r1.status_code == 201
        assert r1.json()["name"] == "team-md"

        # Zip upload succeeds
        r2 = client.post(
            "/api/v1/dalton/team-skills",
            files={"file": ("team-zip.zip", wrap_single_skill_md(_skill_md("team-zip")), "application/zip")},
        )
        assert r2.status_code == 201
        assert r2.json()["name"] == "team-zip"

        # Duplicate team skill returns 409 team_skill_exists
        r_dup = client.post(
            "/api/v1/dalton/team-skills",
            files={"file": ("SKILL.md", _skill_md("team-md"), "text/markdown")},
        )
        assert r_dup.status_code == 409
        assert r_dup.json()["detail"]["code"] == "team_skill_exists"

        # Reserved built-in name returns 409 skill_name_reserved
        r_res = client.post(
            "/api/v1/dalton/team-skills",
            files={"file": ("SKILL.md", _skill_md("reserved-builtin"), "text/markdown")},
        )
        assert r_res.status_code == 409
        assert r_res.json()["detail"]["code"] == "skill_name_reserved"


def test_upload_cleans_up_object_on_unique_conflict_and_delete_is_object_first() -> None:
    app = _make_app(override_admin=True, admin_user_id="admin-1")
    mock_del_conflict = create_autospec(mod.delete_team_skill_archive, return_value=True)
    with (
        patch.object(mod, "reserved_skill_names", create_autospec(mod.reserved_skill_names, return_value=frozenset())),
        patch.object(mod, "get_team_skill", create_autospec(mod.get_team_skill, return_value=None)),
        patch.object(mod.skill_archive_storage, "is_configured", create_autospec(mod.skill_archive_storage.is_configured, return_value=True)),
        patch.object(mod, "store_team_skill_archive", create_autospec(mod.store_team_skill_archive, return_value="team-skills/id-1/abc.zip")),
        patch.object(mod, "insert_team_skill", create_autospec(mod.insert_team_skill, side_effect=TeamSkillNameExists("team-race"))),
        patch.object(mod, "delete_team_skill_archive", mock_del_conflict),
    ):
        resp = TestClient(app).post(
            "/api/v1/dalton/team-skills",
            files={"file": ("SKILL.md", _skill_md("team-race"), "text/markdown")},
        )
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "team_skill_exists"
        mock_del_conflict.assert_awaited_once_with("team-skills/id-1/abc.zip")

    existing_row = {
        "team_skill_id": "id-1",
        "name": "team-race",
        "archive_key": "team-skills/id-1/abc.zip",
    }

    # Storage delete failure returns 502 and KEEPS the DB row for retry
    mock_db_delete_fail = create_autospec(mod.delete_team_skill, return_value=existing_row)
    with (
        patch.object(mod, "get_team_skill", create_autospec(mod.get_team_skill, return_value=existing_row)),
        patch.object(mod, "delete_team_skill_archive", create_autospec(mod.delete_team_skill_archive, return_value=False)),
        patch.object(mod, "delete_team_skill", mock_db_delete_fail),
    ):
        fail_resp = TestClient(app).delete("/api/v1/dalton/team-skills/team-race")
        assert fail_resp.status_code == 502
        mock_db_delete_fail.assert_not_awaited()

    # Storage delete success removes DB row and returns 204
    mock_del_obj_ok = create_autospec(mod.delete_team_skill_archive, return_value=True)
    mock_db_delete_ok = create_autospec(mod.delete_team_skill, return_value=existing_row)
    with (
        patch.object(mod, "get_team_skill", create_autospec(mod.get_team_skill, return_value=existing_row)),
        patch.object(mod, "delete_team_skill_archive", mock_del_obj_ok),
        patch.object(mod, "delete_team_skill", mock_db_delete_ok),
    ):
        del_resp = TestClient(app).delete("/api/v1/dalton/team-skills/team-race")
        assert del_resp.status_code == 204
        mock_del_obj_ok.assert_awaited_once_with("team-skills/id-1/abc.zip")
        mock_db_delete_ok.assert_awaited_once_with("team-race", team_skill_id="id-1")

    with patch.object(mod, "get_team_skill", create_autospec(mod.get_team_skill, return_value=None)):
        miss = TestClient(app).delete("/api/v1/dalton/team-skills/no-such-skill")
        assert miss.status_code == 404


def test_content_preview_for_team_skill_and_builtin_gate() -> None:
    app = _make_app(reader_user_id="external-1")
    validated = validate_skill_archive(wrap_single_skill_md(_skill_md("team-doc")), upload=True)
    row = {
        "team_skill_id": "11111111-1111-1111-1111-111111111111",
        "name": "team-doc",
        "description": "Helps the team",
        "content_hash": validated.content_hash,
        "archive_key": None,
        "archive_bytes": len(validated.canonical_zip),
        "file_count": 1,
    }
    with (
        patch.object(mod, "get_team_skill", create_autospec(mod.get_team_skill, return_value=row)),
        patch.object(mod, "fetch_team_skill_archive", create_autospec(mod.fetch_team_skill_archive, return_value=validated.canonical_zip)),
    ):
        r = TestClient(app).get("/api/v1/dalton/team-skills/team-doc/content")
    assert r.status_code == 200
    assert r.json()["name"] == "team-doc"
    assert "Body." in r.json()["content"]

    # Non-team name goes through shared upstream _resolve_builtin_skill_folder with disabled_skills=frozenset()
    mock_preview = create_autospec(
        mod._resolve_builtin_skill_folder,
        side_effect=HTTPException(status_code=404, detail="Skill not found"),
    )
    with (
        patch.object(mod, "get_team_skill", create_autospec(mod.get_team_skill, return_value=None)),
        patch.object(mod, "_resolve_builtin_skill_folder", mock_preview),
    ):
        r_hidden = TestClient(app).get("/api/v1/dalton/team-skills/secret-builtin/content")
    assert r_hidden.status_code == 404
    mock_preview.assert_awaited_once_with("external-1", "secret-builtin", disabled_skills=frozenset())


@pytest.mark.asyncio
async def test_resolve_builtin_skill_folder_blocks_hidden_and_withheld(tmp_path: Path) -> None:
    skill_dir = tmp_path / "demo-builtin"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("---\nname: demo-builtin\ndescription: Demo\n---\n\nHi\n", encoding="utf-8")

    fake_audience = SimpleNamespace(flags={"f": True})
    fake_hidden = SimpleNamespace(hidden=True)
    fake_visible = SimpleNamespace(hidden=False)

    def _allow_all(_key: str) -> bool:
        return True

    with (
        patch.object(skills_app, "skill_audience", create_autospec(skills_app.skill_audience, return_value=fake_audience)),
        patch.object(skills_app, "reader_feature_gate", create_autospec(skills_app.reader_feature_gate, return_value=_allow_all)),
        patch.object(skills_app, "computer_withheld_skills", create_autospec(skills_app.computer_withheld_skills, return_value=frozenset())),
        patch.object(skills_app, "configured_skill_dirs", create_autospec(skills_app.configured_skill_dirs, return_value=[tmp_path])),
        patch.object(skills_app, "build_effective_skill_registry", create_autospec(skills_app.build_effective_skill_registry, return_value={"demo-builtin": fake_hidden})),
        patch.object(skills_app, "resolve_skill_dir", create_autospec(skills_app.resolve_skill_dir, return_value=skill_dir)),
    ):
        with pytest.raises(HTTPException) as exc:
            await skills_app._resolve_builtin_skill_folder("u-1", "demo-builtin", disabled_skills=frozenset())
        assert exc.value.status_code == 404

    with (
        patch.object(skills_app, "skill_audience", create_autospec(skills_app.skill_audience, return_value=fake_audience)),
        patch.object(skills_app, "reader_feature_gate", create_autospec(skills_app.reader_feature_gate, return_value=_allow_all)),
        patch.object(skills_app, "computer_withheld_skills", create_autospec(skills_app.computer_withheld_skills, return_value=frozenset())),
        patch.object(skills_app, "configured_skill_dirs", create_autospec(skills_app.configured_skill_dirs, return_value=[tmp_path])),
        patch.object(skills_app, "build_effective_skill_registry", create_autospec(skills_app.build_effective_skill_registry, return_value={"demo-builtin": fake_visible})),
        patch.object(skills_app, "resolve_skill_dir", create_autospec(skills_app.resolve_skill_dir, return_value=skill_dir)),
    ):
        folder = await skills_app._resolve_builtin_skill_folder("u-1", "demo-builtin", disabled_skills=frozenset())
        assert "SKILL.md" in folder.files
