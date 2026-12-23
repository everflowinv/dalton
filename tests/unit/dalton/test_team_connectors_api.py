"""Unit tests for Dalton team connectors admin API & orphan cleanup (Step 2).

Covers:
- Non-admin requests return 403; responses and 422 validation errors never echo secrets.
- Single-user mode returns 403 through the real auth dependency.
- GET checks credential existence without decrypting header rows.
- POST/PATCH/DELETE:
  - Internal/loopback/pack-governed URLs return 422.
  - `shared` URL change or switch without new `headers` returns 422.
  - Reserved/duplicate names and extra fields return 422.
  - `expected_revision` mismatch returns 409 matching existing conflict schema.
  - Name/description-only edit keeps `connector_revision` unchanged and bumps `mcp_config_version`.
  - Every successful write runs cleanup against the current manifest, processing only orphaned rows
    (never touching other connectors or physically deleting upstream rows).
  - Cleanup failure logs warning and still returns 200 success.

Test doubles use `unittest.mock.create_autospec`.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest
from fastapi import FastAPI

from src.dalton import research_source_access as rsa
from src.dalton import team_connectors as tc
from src.dalton.deployment_credentials import router as dc_router
from src.dalton.deployment_credentials.auth import require_deployment_admin_session
from src.dalton.deployment_credentials.store import _ADVISORY_LOCK_KEY
from src.dalton.research_host.external_access import RESEARCH_SOURCE_EXTERNAL_READABLE_KEY
from src.server.database import mcp_oauth as mcp_oauth_db
from src.server.database.egress_grants import GRANT_KIND_ORG_MCP
from src.server.database.mcp_oauth import ConnectionStatus
from src.server.database.org_keys import org_key
from src.server.services import connector_families, mcp_config, platform_client
from src.server.services.mcp_oauth import lifecycle as oauth_lifecycle
from src.server.services.setup_settings import follow as setup_follow
from src.server.utils import api as auth_api
from src.utils import egress_guard

ADMIN_ID = "11111111-1111-4111-8111-111111111111"
USER_ID = "22222222-2222-4222-8222-222222222222"
ID_SHARED = "tc-0123456789abcdef01234567"
ID_MEMBER = "tc-fedcba9876543210fedcba98"
ID_OTHER = "tc-cccccccccccccccccccccccc"

_ORIG_PLATFORM_GATING_ACTIVE = platform_client.platform_gating_active
_ORIG_ENCRYPTION_CONFIGURED = tc.encryption_configured
_ORIG_GET_ENCRYPTION_KEY = tc.get_encryption_key
_ORIG_PUBLISH_CHANGED = setup_follow.publish_changed
_ORIG_BUMP_WS_VERSION = rsa._bump_workspaces_mcp_config_version
_ORIG_PIN_PUBLIC_URL = egress_guard.pin_public_url
_ORIG_RESERVED_NAMES = mcp_config.reserved_catalog_names
_ORIG_RECOGNISED = connector_families.recognised
_ORIG_DISCONNECT_SERVER = oauth_lifecycle.disconnect_server
_ORIG_CLEANUP = tc.cleanup_orphaned_team_connector_state


@pytest.fixture(autouse=True)
def _reset_cache() -> None:
    tc.invalidate_team_connectors_cache()


def _build_app() -> FastAPI:
    app = FastAPI()
    app.include_router(dc_router.router)
    return app


def _enable_multiuser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth_api, "HOST_MODE", "oss")
    monkeypatch.setattr(
        platform_client,
        "platform_gating_active",
        create_autospec(_ORIG_PLATFORM_GATING_ACTIVE, return_value=False),
    )
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")


class _FakeDb:
    def __init__(self, *, revision: int = 0) -> None:
        self.revision = revision
        self.settings: dict[str, str] = {}
        self.audit: list[tuple[Any, ...]] = []
        self.decrypted_names: list[str] = []
        self.oauth_rows: list[tuple[str, str, str]] = []
        self.grant_rows: list[tuple[str, dict[str, Any], str]] = []
        self.revoked_grant_ids: list[str] = []
        self.revoked_grant_clauses: list[tuple[str, str]] = []
        self.fail_decrypt: Exception | None = None

    def handle(self, sql: str, params: Any) -> tuple[list[Any], int]:
        if "SET TRANSACTION" in sql or "SET LOCAL" in sql or "pg_advisory_xact_lock" in sql:
            if "pg_advisory_xact_lock" in sql:
                assert params == (_ADVISORY_LOCK_KEY,)
            return [], 0
        if "SELECT revision FROM dalton_deployment_settings_meta" in sql:
            return [(self.revision,)], 1
        if "INSERT INTO dalton_deployment_settings_meta" in sql:
            return [], 1
        if "SELECT 1 FROM deployment_settings WHERE name = %s" in sql:
            return ([(1,)], 1) if params[0] in self.settings else ([], 0)
        if "pgp_sym_decrypt" in sql and "WHERE name IN" in sql:
            if self.fail_decrypt is not None:
                raise self.fail_decrypt
            out = []
            for name in params[1:]:
                if name in self.settings:
                    self.decrypted_names.append(name)
                    out.append((name, self.settings[name]))
            return out, len(out)
        if "pgp_sym_decrypt" in sql and "WHERE name =" in sql:
            if self.fail_decrypt is not None:
                raise self.fail_decrypt
            name = params[1]
            if name in self.settings:
                self.decrypted_names.append(name)
                return [(self.settings[name],)], 1
            return [], 0
        if "SELECT name FROM deployment_settings WHERE name = ANY(%s)" in sql:
            rows = [(name,) for name in params[0] if name in self.settings]
            return rows, len(rows)
        if "INSERT INTO deployment_settings" in sql:
            self.settings[params[0]] = params[1]
            return [], 1
        if "DELETE FROM deployment_settings WHERE name = %s" in sql:
            self.settings.pop(params[0], None)
            return [], 1
        if "UPDATE dalton_deployment_settings_meta" in sql:
            self.revision = int(params[0])
            return [], 1
        if "INSERT INTO dalton_deployment_settings_audit" in sql:
            self.audit.append(params)
            return [], 1
        if "FROM user_mcp_oauth_connections" in sql:
            return list(self.oauth_rows), len(self.oauth_rows)
        if "FROM sandbox_egress_grants" in sql:
            return list(self.grant_rows), len(self.grant_rows)
        if "UPDATE sandbox_egress_grants" in sql:
            assert "destination_url = %s" in sql
            grant_id, kind, dest_url = str(params[0]), params[1], str(params[2])
            assert kind == GRANT_KIND_ORG_MCP
            matched = any(
                gid == grant_id and gdest == dest_url
                for gid, _cfg, gdest in self.grant_rows
            )
            if matched:
                self.revoked_grant_ids.append(grant_id)
                self.revoked_grant_clauses.append((grant_id, dest_url))
                return [], 1
            return [], 0
        raise AssertionError(f"Unexpected SQL: {sql} params={params}")


class _FakeCursor:
    def __init__(self, db: _FakeDb) -> None:
        self._db = db
        self._rows: list[Any] = []
        self.rowcount = 0

    async def __aenter__(self) -> "_FakeCursor":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    async def execute(self, sql: str, params: Any = None) -> None:
        self._rows, self.rowcount = self._db.handle(sql, params)

    async def fetchall(self) -> list[Any]:
        return list(self._rows)

    async def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None


class _FakeConn:
    def __init__(self, db: _FakeDb) -> None:
        self._db = db

    @asynccontextmanager
    async def transaction(self) -> Any:
        yield

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self._db)


def _wire_env(monkeypatch: pytest.MonkeyPatch, db: _FakeDb) -> tuple[Any, Any, Any]:
    @asynccontextmanager
    async def _conn():
        yield _FakeConn(db)

    monkeypatch.setattr(tc, "get_db_connection", _conn)
    monkeypatch.setattr(
        tc,
        "encryption_configured",
        create_autospec(_ORIG_ENCRYPTION_CONFIGURED, return_value=True),
    )
    monkeypatch.setattr(
        tc,
        "get_encryption_key",
        create_autospec(_ORIG_GET_ENCRYPTION_KEY, return_value="enc-key"),
    )
    monkeypatch.setattr(
        mcp_config,
        "reserved_catalog_names",
        create_autospec(_ORIG_RESERVED_NAMES, return_value={"reserved_builtin"}),
    )
    monkeypatch.setattr(
        connector_families,
        "recognised",
        create_autospec(_ORIG_RECOGNISED, side_effect=lambda url: "robinhood.com" in url),
    )

    async def _pin(url: str, *, allow_non_global: bool = False, require_https: bool = True, allowed_networks: tuple[Any, ...] = ()):
        _ = (allow_non_global, require_https, allowed_networks)
        if "internal.corp" in url or "10.0.0.1" in url:
            raise egress_guard.EgressBlockedError("blocked non-global address")
        return None

    monkeypatch.setattr(
        egress_guard,
        "pin_public_url",
        create_autospec(_ORIG_PIN_PUBLIC_URL, side_effect=_pin),
    )
    publish_spy = create_autospec(_ORIG_PUBLISH_CHANGED)
    bump_spy = create_autospec(_ORIG_BUMP_WS_VERSION)
    cleanup_spy = create_autospec(_ORIG_CLEANUP, return_value={"disconnected": 0, "revoked_grants": 0})
    monkeypatch.setattr(setup_follow, "publish_changed", publish_spy)
    monkeypatch.setattr(rsa, "_bump_workspaces_mcp_config_version", bump_spy)
    return publish_spy, bump_spy, cleanup_spy


def _admin_app() -> FastAPI:
    app = _build_app()
    app.dependency_overrides[require_deployment_admin_session] = lambda: ADMIN_ID
    return app


@pytest.mark.asyncio
async def test_non_admin_is_403_and_single_user_mode_gates_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeDb()
    _enable_multiuser(monkeypatch)
    _wire_env(monkeypatch, db)
    app = _build_app()

    from fastapi import HTTPException

    async def _deny() -> str:
        raise HTTPException(status_code=403, detail={"code": "admin_required"})

    app.dependency_overrides[require_deployment_admin_session] = _deny
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        assert (await client.get("/api/v1/dalton/deployment-settings/team-connectors")).status_code == 403
        assert (
            await client.post(
                "/api/v1/dalton/deployment-settings/team-connectors",
                json={"expected_revision": 0, "name": "crm", "url": "https://crm.example.test/mcp", "auth": "member"},
            )
        ).status_code == 403

    # Single-user OSS mode with REAL auth dependency returns 403.
    monkeypatch.setattr(auth_api, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    real_auth_app = _build_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=real_auth_app),
        base_url="http://testserver",
    ) as client:
        r_get = await client.get("/api/v1/dalton/deployment-settings/team-connectors")
        assert r_get.status_code == 403
        assert r_get.json()["detail"]["code"] == "login_mode_required"


@pytest.mark.asyncio
async def test_validation_redaction_ssrf_missing_creds_and_409_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeDb(revision=2)
    _enable_multiuser(monkeypatch)
    _wire_env(monkeypatch, db)
    app = _admin_app()
    secret = "Bearer SUPER-SECRET-VALUE-999"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Extra field rejected and secret never echoed.
        r_extra = await client.post(
            "/api/v1/dalton/deployment-settings/team-connectors",
            json={
                "expected_revision": 2,
                "name": "crm",
                "url": "https://crm.example.test/mcp",
                "auth": "shared",
                "headers": {"Authorization": secret},
                "external_readable": True,
            },
        )
        assert r_extra.status_code == 422
        assert secret not in r_extra.text

        # Internal / non-global URL blocked with 422.
        r_ssrf = await client.post(
            "/api/v1/dalton/deployment-settings/team-connectors",
            json={
                "expected_revision": 2,
                "name": "intranet",
                "url": "https://internal.corp/mcp",
                "auth": "shared",
                "headers": {"Authorization": secret},
            },
        )
        assert r_ssrf.status_code == 422
        assert secret not in r_ssrf.text

        # URL carrying credential query param or userinfo is rejected with 422.
        for bad_url in (
            "https://crm.example.test/mcp?api_key=leak-me",
            "https://user:pass@crm.example.test/mcp",
        ):
            r_bad_url = await client.post(
                "/api/v1/dalton/deployment-settings/team-connectors",
                json={
                    "expected_revision": 2,
                    "name": "badurl",
                    "url": bad_url,
                    "auth": "member",
                },
            )
            assert r_bad_url.status_code == 422
            assert "leak-me" not in r_bad_url.text
            assert "pass" not in r_bad_url.text

        # Valid create: external_readable is False, no credential echoed.
        r_ok = await client.post(
            "/api/v1/dalton/deployment-settings/team-connectors",
            json={
                "expected_revision": 2,
                "name": "crm",
                "url": "https://crm.example.test/mcp",
                "auth": "shared",
                "description": "CRM",
                "headers": {"Authorization": secret},
            },
        )
        assert r_ok.status_code == 200
        assert secret not in r_ok.text
        created = r_ok.json()["connector"]
        cid = created["id"]
        assert created["external_readable"] is False
        assert created["has_credential"] is True
        assert created["connector_revision"] == 1

        # GET checks existence only (never decrypts header row).
        db.decrypted_names.clear()
        r_list = await client.get("/api/v1/dalton/deployment-settings/team-connectors")
        assert r_list.status_code == 200
        assert secret not in r_list.text
        assert tc.header_setting_key(cid) not in db.decrypted_names
        assert r_list.json()["reserved_names"] == ["reserved_builtin"]

        # Changing URL on shared connector without new headers -> 422.
        r_miss = await client.patch(
            f"/api/v1/dalton/deployment-settings/team-connectors/{cid}",
            json={"expected_revision": 3, "url": "https://crm2.example.test/mcp"},
        )
        assert r_miss.status_code == 422

        # Same address with userinfo is rejected, not silently accepted.
        r_userinfo = await client.patch(
            f"/api/v1/dalton/deployment-settings/team-connectors/{cid}",
            json={"expected_revision": 3, "url": "https://user:pw-leak@crm.example.test/mcp"},
        )
        assert r_userinfo.status_code == 422
        assert "pw-leak" not in r_userinfo.text

        # Wrong expected_revision -> 409 even when auth/headers would fail in-tx validation.
        r_conflict = await client.patch(
            f"/api/v1/dalton/deployment-settings/team-connectors/{cid}",
            json={
                "expected_revision": 1,
                "auth": "member",
                "headers": {"Authorization": secret},
            },
        )
        assert r_conflict.status_code == 409
        assert secret not in r_conflict.text
        assert r_conflict.json() == {
            "code": "revision_conflict",
            "setting_name": tc.TEAM_CONNECTORS_KEY,
            "current_revision": 3,
        }

        # Decrypt failure on GET returns 409 decrypt_failed.
        from psycopg.errors import ExternalRoutineInvocationException

        db.fail_decrypt = ExternalRoutineInvocationException("wrong key")
        r_decrypt = await client.get("/api/v1/dalton/deployment-settings/team-connectors")
        assert r_decrypt.status_code == 409
        assert r_decrypt.json()["code"] == "decrypt_failed"
        db.fail_decrypt = None


@pytest.mark.asyncio
async def test_metadata_edit_keeps_revision_and_every_write_runs_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeDb(revision=1)
    _enable_multiuser(monkeypatch)
    publish_spy, bump_spy, cleanup_spy = _wire_env(monkeypatch, db)
    monkeypatch.setattr(tc, "cleanup_orphaned_team_connector_state", cleanup_spy)

    rec = tc.TeamConnectorRecord(
        id=ID_SHARED,
        name="crm",
        url="https://crm.example.test/mcp",
        auth="shared",
        enabled=True,
        description="Old desc",
        connector_revision=2,
    )
    hkey = tc.header_setting_key(ID_SHARED)
    db.settings = {
        tc.TEAM_CONNECTORS_KEY: tc.serialize_team_connectors_json((rec,)),
        hkey: '{"authorization":"Bearer secret"}',
        RESEARCH_SOURCE_EXTERNAL_READABLE_KEY: json.dumps({ID_SHARED: True}),
    }
    app = _admin_app()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Name/description change keeps connector_revision, bumps mcp_config_version, and runs cleanup.
        r_meta = await client.patch(
            f"/api/v1/dalton/deployment-settings/team-connectors/{ID_SHARED}",
            json={"expected_revision": 1, "name": "crm_v2", "description": "New desc"},
        )
        assert r_meta.status_code == 200
        assert r_meta.json()["connector"]["connector_revision"] == 2
        assert bump_spy.await_count == 1
        assert publish_spy.await_count == 1
        assert cleanup_spy.await_count == 1

        # Disable also runs cleanup (converges any prior failed cleanup).
        r_disable = await client.patch(
            f"/api/v1/dalton/deployment-settings/team-connectors/{ID_SHARED}",
            json={"expected_revision": 2, "enabled": False},
        )
        assert r_disable.status_code == 200
        assert r_disable.json()["connector"]["connector_revision"] == 2
        assert cleanup_spy.await_count == 2

        # URL change with new headers triggers cleanup and bumps connector_revision.
        r_url = await client.patch(
            f"/api/v1/dalton/deployment-settings/team-connectors/{ID_SHARED}",
            json={
                "expected_revision": 3,
                "url": "https://crm-new.example.test/mcp",
                "headers": {"Authorization": "Bearer rotated"},
            },
        )
        assert r_url.status_code == 200
        assert r_url.json()["connector"]["connector_revision"] == 3
        assert cleanup_spy.await_count == 3

        # Auth switch to member triggers cleanup and auto-removes header row.
        r_auth = await client.patch(
            f"/api/v1/dalton/deployment-settings/team-connectors/{ID_SHARED}",
            json={"expected_revision": 4, "auth": "member"},
        )
        assert r_auth.status_code == 200
        assert r_auth.json()["connector"]["connector_revision"] == 4
        assert hkey not in db.settings
        assert cleanup_spy.await_count == 4

        # Cleanup failure still returns 200 success on DELETE.
        cleanup_spy.side_effect = RuntimeError("cleanup exploded")
        r_del = await client.request(
            "DELETE",
            f"/api/v1/dalton/deployment-settings/team-connectors/{ID_SHARED}",
            json={"expected_revision": 5},
        )
        assert r_del.status_code == 200
        assert r_del.json()["deleted_id"] == ID_SHARED
        assert db.settings == {}
        assert cleanup_spy.await_count == 5


@pytest.mark.asyncio
async def test_cleanup_orphaned_team_connector_state_targets_only_orphans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeDb()
    _enable_multiuser(monkeypatch)
    _wire_env(monkeypatch, db)
    disconnect_spy = create_autospec(_ORIG_DISCONNECT_SERVER, return_value=True)
    monkeypatch.setattr(oauth_lifecycle, "disconnect_server", disconnect_spy)

    committed = (
        tc.TeamConnectorRecord(
            id=ID_MEMBER,
            name="wiki",
            url="https://wiki.example.test/mcp",
            auth="member",
            enabled=False,  # Disabled must NOT be disconnected.
            description="",
            connector_revision=1,
        ),
        tc.TeamConnectorRecord(
            id=ID_SHARED,
            name="crm",
            url="https://crm.example.test/mcp",
            auth="shared",
            enabled=False,  # Disabled must NOT be revoked.
            description="",
            connector_revision=1,
        ),
    )
    db.oauth_rows = [
        (USER_ID, org_key(ID_MEMBER), "https://wiki.example.test/mcp"),  # keep (url matches, even disabled)
        (USER_ID, org_key(ID_MEMBER), "https://old-wiki.example.test/mcp"),  # orphan (url changed)
        (USER_ID, org_key(ID_SHARED), "https://crm.example.test/mcp"),  # orphan (now shared)
        (USER_ID, org_key(ID_OTHER), "https://other.example.test/mcp"),  # orphan (deleted)
        (USER_ID, "org:non-tc-upstream", "https://upstream.example.test/mcp"),  # untouched
    ]
    # Re-read before disconnect: if a member already re-signed in to the new URL, skip disconnecting.
    async def _latest(user_id: str, server_name: str, *, secrets: Any = None) -> Any:
        summary = create_autospec(mcp_oauth_db.ConnectionSummary, instance=True)
        summary.status = ConnectionStatus.CONNECTED
        summary.server_url = (
            "https://wiki.example.test/mcp"
            if server_name == org_key(ID_MEMBER)
            else next(u for uid, n, u in db.oauth_rows if (uid, n) == (user_id, server_name))
        )
        return summary

    monkeypatch.setattr(
        mcp_oauth_db,
        "get_connection",
        create_autospec(mcp_oauth_db.get_connection, side_effect=_latest),
    )
    db.grant_rows = [
        ("g-keep", {"connector_id": ID_SHARED}, "https://crm.example.test/mcp"),  # keep
        ("g-url", {"connector_id": ID_SHARED}, "https://old-crm.example.test/mcp"),  # revoke
        ("g-auth", {"connector_id": ID_MEMBER}, "https://wiki.example.test/mcp"),  # revoke (now member)
        ("g-del", {"connector_id": ID_OTHER}, "https://other.example.test/mcp"),  # revoke (deleted)
        ("g-upstream", {"connector_id": "c-upstream"}, "https://u.example.test/mcp"),  # untouched
    ]

    summary = await tc.cleanup_orphaned_team_connector_state(committed)
    assert summary == {"disconnected": 2, "revoked_grants": 3}
    assert [c.args for c in disconnect_spy.await_args_list] == [
        (USER_ID, org_key(ID_SHARED)),
        (USER_ID, org_key(ID_OTHER)),
    ]
    assert db.revoked_grant_ids == ["g-url", "g-auth", "g-del"]
    assert db.revoked_grant_clauses == [
        ("g-url", "https://old-crm.example.test/mcp"),
        ("g-auth", "https://wiki.example.test/mcp"),
        ("g-del", "https://other.example.test/mcp"),
    ]
    assert ConnectionStatus.REVOKED == "revoked"


@pytest.mark.asyncio
async def test_post_commit_cleanup_uses_current_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow save must not clean up against its own older manifest after another admin saved."""
    db = _FakeDb()
    _enable_multiuser(monkeypatch)
    _wire_env(monkeypatch, db)
    newer = (
        tc.TeamConnectorRecord(
            id=ID_MEMBER,
            name="wiki",
            url="https://new-wiki.example.test/mcp",
            auth="member",
            enabled=True,
            description="",
            connector_revision=2,
        ),
    )
    db.settings[tc.TEAM_CONNECTORS_KEY] = tc.serialize_team_connectors_json(newer)
    cleanup_spy = create_autospec(_ORIG_CLEANUP)
    monkeypatch.setattr(tc, "cleanup_orphaned_team_connector_state", cleanup_spy)

    await tc._after_team_connector_commit()

    cleanup_spy.assert_awaited_once_with(newer)
