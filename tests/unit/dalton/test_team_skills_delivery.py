"""Unit tests for team skills storage, CatalogDelivery adapter, materialize, and storage_refs."""

from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path
from unittest.mock import create_autospec, patch

import pytest

from src.dalton.storage_key_prefixes import MAIN_BUCKET_KEY_ROOTS, TEAM_SKILLS_KEY_ROOT
from src.dalton.storage_refs import (
    STARTUP_MAIN_BUCKET_PROBES,
    STRICT_MAIN_BUCKET_CONSUMERS,
    enumerate_snapshot_refs,
)
from src.dalton.team_skills import delivery as team_delivery
from src.dalton.team_skills import storage as team_storage
from src.dalton.team_skills.delivery import load_team_catalog_delivery
from src.dalton.team_skills.storage import (
    build_team_skill_key,
    delete_team_skill_archive,
    fetch_team_skill_archive,
    fetch_team_skill_blob,
    store_team_skill_archive,
    wrap_single_skill_md,
)
from src.server.database.account_disables import AccountDisables
from src.server.services import skill_archive_storage
from src.server.services.org_catalog import delivery as org_delivery
from src.server.services.user_skills import materialize
from src.server.services.user_skills.validate import validate_skill_archive

_REAL_LOAD_USER_SKILL_BUNDLE = materialize.load_user_skill_bundle


def _make_skill_zip(name: str = "team-brief", description: str = "Team brief helper") -> tuple[bytes, str]:
    md = f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n\nHello team.\n".encode("utf-8")
    validated = validate_skill_archive(wrap_single_skill_md(md), upload=True)
    return validated.canonical_zip, validated.content_hash


def test_team_skills_prefix_registered_and_used_in_unique_key() -> None:
    assert TEAM_SKILLS_KEY_ROOT == "team-skills"
    assert TEAM_SKILLS_KEY_ROOT in MAIN_BUCKET_KEY_ROOTS

    hex_digest = "a" * 64
    key1 = build_team_skill_key("11111111-1111-1111-1111-111111111111", f"sha256:{hex_digest}")
    key2 = build_team_skill_key("22222222-2222-2222-2222-222222222222", f"sha256:{hex_digest}")
    assert key1 == f"team-skills/11111111-1111-1111-1111-111111111111/{hex_digest}.zip"
    assert key2 == f"team-skills/22222222-2222-2222-2222-222222222222/{hex_digest}.zip"
    assert key1 != key2

    with pytest.raises(skill_archive_storage.SkillArchiveStorageError):
        build_team_skill_key("../escape", f"sha256:{hex_digest}")
    with pytest.raises(skill_archive_storage.SkillArchiveStorageError):
        build_team_skill_key("11111111-1111-1111-1111-111111111111", "bad-hash")


def test_storage_refs_registers_dalton_team_skills_in_startup_and_strict() -> None:
    startup_names = {p.name for p in STARTUP_MAIN_BUCKET_PROBES}
    strict_names = {s.name for s in STRICT_MAIN_BUCKET_CONSUMERS}
    assert "dalton_team_skills" in startup_names
    assert "dalton_team_skills" in strict_names

    strict_spec = next(s for s in STRICT_MAIN_BUCKET_CONSUMERS if s.name == "dalton_team_skills")
    assert strict_spec.table == "public.dalton_team_skills"
    assert strict_spec.mode == "indexed_exists"


@pytest.mark.asyncio
async def test_enumerate_snapshot_refs_includes_dalton_team_skills() -> None:
    digest = "b" * 64
    team_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    akey = f"team-skills/{team_id}/{digest}.zip"

    class _FakeCursor:
        def __init__(self) -> None:
            self._last_sql = ""

        async def __aenter__(self) -> _FakeCursor:
            return self

        async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        async def execute(self, sql: str, params: object = None) -> None:
            self._last_sql = sql

        async def fetchone(self) -> tuple[object, ...] | None:
            return None

        async def fetchall(self) -> list[tuple[object, ...]]:
            if "FROM dalton_team_skills" in self._last_sql:
                return [(team_id, akey, f"sha256:{digest}")]
            return []

    class _FakeConn:
        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

    from src.dalton import storage_refs

    def _only_team_skills(_cur: object, table: str) -> bool:
        return table == "public.dalton_team_skills"

    with patch.object(
        storage_refs,
        "_table_exists",
        create_autospec(storage_refs._table_exists, side_effect=_only_team_skills),
    ):
        inv = await enumerate_snapshot_refs(_FakeConn())

    team_refs = [r for r in inv.references if r.consumer == "dalton_team_skills"]
    assert len(team_refs) == 1
    assert team_refs[0].object_key == akey
    assert team_refs[0].row_id == team_id
    assert team_refs[0].expected_sha256 == digest
    assert team_refs[0].check_mode == "strict"


@pytest.mark.asyncio
async def test_fetch_team_skill_blob_raises_when_missing() -> None:
    with patch.object(
        team_storage,
        "get_team_skill_archive_blob",
        create_autospec(team_storage.get_team_skill_archive_blob, return_value=None),
    ):
        with pytest.raises(skill_archive_storage.SkillArchiveFetchError):
            await fetch_team_skill_blob("11111111-1111-1111-1111-111111111111")

    with patch.object(
        team_storage,
        "get_team_skill_archive_blob",
        create_autospec(team_storage.get_team_skill_archive_blob, return_value=b"zip-bytes"),
    ):
        assert await fetch_team_skill_blob("11111111-1111-1111-1111-111111111111") == b"zip-bytes"


@pytest.mark.asyncio
async def test_store_and_delete_team_skill_archive_object_storage() -> None:
    data, chash = _make_skill_zip()
    tid = "11111111-1111-1111-1111-111111111111"
    expected_key = build_team_skill_key(tid, chash)
    mock_put = create_autospec(team_storage._storage_upload_bytes, return_value=True)
    mock_del = create_autospec(skill_archive_storage.delete_archive, return_value=True)
    with (
        patch.object(
            skill_archive_storage,
            "is_configured",
            create_autospec(skill_archive_storage.is_configured, return_value=True),
        ),
        patch.object(team_storage, "_storage_upload_bytes", mock_put),
        patch.object(skill_archive_storage, "delete_archive", mock_del),
    ):
        key = await store_team_skill_archive(team_skill_id=tid, content=data, content_hash=chash)
        assert key == expected_key
        mock_put.assert_called_once_with(expected_key, data, "application/zip")
        assert await delete_team_skill_archive(key) is True
        mock_del.assert_awaited_once_with(expected_key)

    with patch.object(
        skill_archive_storage,
        "is_configured",
        create_autospec(skill_archive_storage.is_configured, return_value=False),
    ):
        assert await store_team_skill_archive(team_skill_id=tid, content=data, content_hash=chash) is None


@pytest.mark.asyncio
async def test_catalog_delivery_real_path_and_materialize_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the real catalog_delivery() -> load_user_skill_bundle() path (no mocking of catalog_delivery)."""
    monkeypatch.setenv("USER_SKILLS_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(materialize, "load_user_skill_bundle", _REAL_LOAD_USER_SKILL_BUNDLE)
    data, chash = _make_skill_zip("team-brief", "Team brief helper")
    team_row = {
        "team_skill_id": "33333333-3333-3333-3333-333333333333",
        "name": "team-brief",
        "description": "Team brief helper",
        "content_hash": chash,
        "archive_key": None,
        "archive_bytes": len(data),
        "file_count": 1,
    }
    own_row = {
        "user_skill_id": "own-1",
        "name": "team-brief",
        "description": "Personal copy shadowed by team",
        "content_hash": f"sha256:{hashlib.sha256(b'own').hexdigest()}",
        "archive_key": None,
        "archive_bytes": 10,
        "file_count": 1,
        "workspace_id": None,
        "enabled": True,
        "command": "team-brief",
    }

    with (
        patch.object(org_delivery, "org_member", create_autospec(org_delivery.org_member, return_value=None)),
        patch.object(team_delivery, "list_team_skills", create_autospec(team_delivery.list_team_skills, return_value=[team_row])),
        patch.object(team_storage, "get_team_skill_archive_blob", create_autospec(team_storage.get_team_skill_archive_blob, return_value=data)),
        patch.object(materialize, "list_enabled_user_skills", create_autospec(materialize.list_enabled_user_skills, return_value=[own_row])),
        patch.object(materialize, "get_disabled_builtin_skills", create_autospec(materialize.get_disabled_builtin_skills, return_value=frozenset())),
        patch.object(materialize, "get_skill_command_overrides", create_autospec(materialize.get_skill_command_overrides, return_value={})),
        patch.object(materialize, "list_account_disables", create_autospec(materialize.list_account_disables, return_value=AccountDisables(frozenset(), frozenset()))),
    ):
        cd = await org_delivery.catalog_delivery("user-1")
        assert cd.names == frozenset({"team-brief"})
        row = cd.get("team-brief")
        assert row is not None
        assert row["catalog_item_id"] is None
        assert row["team_skill_id"] == team_row["team_skill_id"]

        bundle = await materialize.load_user_skill_bundle("user-1")

    assert bundle.catalog_names == frozenset({"team-brief"})
    assert [s.name for s in bundle.skills] == ["team-brief"]
    assert bundle.skills[0].description == "Team brief helper"
    assert bundle.dir is not None
    assert (Path(bundle.dir) / "team-brief" / "SKILL.md").is_file()

    # _view_hash distinguishes team read-only rows from same-hash personal rows
    h_own = materialize._view_hash([{"name": "team-brief", "content_hash": chash}])
    h_team = materialize._view_hash([{"name": "team-brief", "content_hash": chash, "team_skill_id": team_row["team_skill_id"]}])
    assert h_own != h_team

    # Inline blob missing raises SkillArchiveFetchError via fetch_skill_archive too
    with patch.object(
        team_storage,
        "get_team_skill_archive_blob",
        create_autospec(team_storage.get_team_skill_archive_blob, return_value=None),
    ):
        with pytest.raises(skill_archive_storage.SkillArchiveFetchError):
            await materialize.fetch_skill_archive("user-1", row)

    # Empty team skills falls back to NO_CATALOG
    with patch.object(
        team_delivery,
        "list_team_skills",
        create_autospec(team_delivery.list_team_skills, return_value=[]),
    ):
        assert await load_team_catalog_delivery("user-1") is org_delivery.NO_CATALOG

    # Unreadable ones are unknown, not absent, so nothing stored about them is dropped
    with patch.object(
        team_delivery,
        "list_team_skills",
        create_autospec(team_delivery.list_team_skills, side_effect=RuntimeError("db down")),
    ):
        assert (await load_team_catalog_delivery("user-1")).known is False

    # Direct fetch_team_skill_archive uses object storage when archive_key present
    mock_fetch = create_autospec(skill_archive_storage.fetch_archive, return_value=data)
    with patch.object(skill_archive_storage, "fetch_archive", mock_fetch):
        fetched = await fetch_team_skill_archive({**team_row, "archive_key": "team-skills/x/y.zip"})
        assert fetched == data
        mock_fetch.assert_awaited_once_with("team-skills/x/y.zip")

    # Sanity check: wrap_single_skill_md produces a valid zip containing SKILL.md
    wrapped = wrap_single_skill_md(b"---\nname: a\ndescription: b\n---\n")
    with zipfile.ZipFile(io.BytesIO(wrapped)) as zf:
        assert zf.namelist() == ["SKILL.md"]
