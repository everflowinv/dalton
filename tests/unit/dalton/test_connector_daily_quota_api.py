"""Unit tests for admin connector daily quota settings API (687 Step 2).

Covers:
- Admin GET/PUT `/api/v1/dalton/deployment-settings/connector-daily-quotas` with `Cache-Control: no-store`
- Non-admin (internal/external) -> 403, unauthenticated -> 401
- Invalid quota values (negative, float, bool, string, unknown tier) -> 422
- Unknown / non-quota connector_id -> 422
- Optimistic lock mismatch (`expected_revision`) -> 409 `revision_conflict`
- Clearing override via `null` removes the tier key from stored JSON, restores declared default,
  deletes row when empty, and appends `action="clear"` audit entry
- Core profile / disabled capability returns empty connector list
- `DALTON_ROUTE_CAPABILITY_REGISTRY` registration & live `/admin/sources` metadata propagation
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
from typing import Any
from unittest.mock import create_autospec

from fastapi import FastAPI
import httpx
import pytest

from src.dalton import research_source_access as rsa
from src.dalton.auth import roles as dalton_roles
from src.dalton.capabilities import (
    CORE_CAPABILITY,
    DALTON_ROUTE_CAPABILITY_REGISTRY,
    CapabilityId,
)
from src.dalton.deployment_credentials import auth as dc_auth
from src.dalton.deployment_credentials import router as dc_router
from src.dalton.profile import DeploymentProfile
from src.dalton.research_host.connector_quota import (
    CONNECTOR_DAILY_QUOTA_KEY,
    ConnectorDailyQuotaSpec,
    resolve_connector_daily_quota,
)
from src.dalton.research_host.connector_registry import extract_connector_source_meta


class _InMemoryDeploymentSettingsDB:
    """Minimal psycopg3-compatible async DB stub for `deployment_settings` CAS + audit tests."""

    def __init__(self, *, initial_revision: int = 0) -> None:
        self.revision = initial_revision
        self.saved_blob: dict[str, str] = {}
        self.audit_rows: list[tuple[Any, ...]] = []

    def connection(self) -> Any:
        db = self

        class _Cursor:
            def __init__(self) -> None:
                self._next: Any = None

            async def __aenter__(self) -> _Cursor:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
                norm = " ".join(sql.split())
                if "SELECT revision FROM dalton_deployment_settings_meta" in norm:
                    self._next = (db.revision,)
                elif "SELECT pgp_sym_decrypt" in norm:
                    key = params[1]
                    if key in db.saved_blob:
                        if "updated_at" in norm:
                            self._next = (db.saved_blob[key], None)
                        else:
                            self._next = (db.saved_blob[key],)
                    else:
                        self._next = None
                elif "INSERT INTO deployment_settings" in norm:
                    db.saved_blob[params[0]] = params[1]
                    self._next = None
                elif "DELETE FROM deployment_settings" in norm:
                    db.saved_blob.pop(params[0], None)
                    self._next = None
                elif "UPDATE dalton_deployment_settings_meta" in norm:
                    db.revision = int(params[0])
                    self._next = None
                elif "INSERT INTO dalton_deployment_settings_audit" in norm:
                    db.audit_rows.append(params)
                    self._next = None
                else:
                    self._next = None

            async def fetchone(self) -> Any:
                return self._next

        class _Tx:
            async def __aenter__(self) -> None:
                return None

            async def __aexit__(self, *args: Any) -> None:
                return None

        class _Conn:
            def transaction(self) -> _Tx:
                return _Tx()

            def cursor(self) -> _Cursor:
                return _Cursor()

        return _Conn()

    def patch_pool(self, monkeypatch: pytest.MonkeyPatch) -> None:
        @asynccontextmanager
        async def _fake_get_db_connection(conn: Any = None):
            yield conn if conn is not None else self.connection()

        monkeypatch.setattr(
            rsa,
            "get_db_connection",
            create_autospec(rsa.get_db_connection, side_effect=_fake_get_db_connection),
        )


def _demo_catalog(*, enabled_cap: CapabilityId = CapabilityId.ALPHAENGINE) -> rsa.SourceCatalog:
    return rsa.SourceCatalog(
        sources=(
            rsa.DeclaredSource(
                source_id="demo-search",
                server_name="dalton_demo_search",
                required_capabilities=(enabled_cap,),
                require_all_capabilities=True,
                default_external_readable=True,
                label_zh="示例研报检索",
                label_en="Demo Research Search",
                daily_quota=ConnectorDailyQuotaSpec(default_internal=600, default_external=300),
            ),
            rsa.DeclaredSource(
                source_id="company-wiki",
                server_name="dalton_wiki",
                required_capabilities=(),
                require_all_capabilities=True,
                default_external_readable=False,
                label_zh="团队知识库",
                label_en="Company Wiki",
                daily_quota=None,
            ),
        ),
        federated_aliases={},
        from_live_host=False,
    )


def _setup_admin_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    role: str = "admin",
    profile: DeploymentProfile = DeploymentProfile.EVERFLOW,
    caps: frozenset[CapabilityId] = frozenset({CapabilityId.ALPHAENGINE}),
    catalog: rsa.SourceCatalog | None = None,
) -> FastAPI:
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-enc-key-lane687-32bytes-ok!")
    monkeypatch.setattr(
        dc_auth,
        "dispatch_oss_user_id",
        create_autospec(dc_auth.dispatch_oss_user_id, return_value=f"user-{role}"),
    )
    monkeypatch.setattr(
        dalton_roles,
        "get_user_role",
        create_autospec(dalton_roles.get_user_role, return_value=role),
    )
    monkeypatch.setattr(
        dc_router,
        "resolve_profile",
        create_autospec(dc_router.resolve_profile, return_value=profile),
    )
    monkeypatch.setattr(
        rsa,
        "effective_capabilities",
        create_autospec(rsa.effective_capabilities, return_value=caps),
    )
    if catalog is not None:
        monkeypatch.setattr(
            rsa,
            "resolve_source_catalog_async",
            create_autospec(rsa.resolve_source_catalog_async, return_value=catalog),
        )
    app = FastAPI()
    app.include_router(dc_router.router)
    return app


def test_routes_registered_in_capability_registry() -> None:
    assert (
        DALTON_ROUTE_CAPABILITY_REGISTRY[
            ("deployment_credentials/router.py", "get_connector_daily_quotas_endpoint")
        ]
        is CORE_CAPABILITY
    )
    assert (
        DALTON_ROUTE_CAPABILITY_REGISTRY[
            ("deployment_credentials/router.py", "put_connector_daily_quotas_endpoint")
        ]
        is CORE_CAPABILITY
    )


@pytest.mark.asyncio
async def test_unauthenticated_returns_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-enc-key-lane687-32bytes-ok!")
    app = FastAPI()
    app.include_router(dc_router.router)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8000",
    ) as client:
        r_get = await client.get("/api/v1/dalton/deployment-settings/connector-daily-quotas")
        r_put = await client.put(
            "/api/v1/dalton/deployment-settings/connector-daily-quotas",
            json={"expected_revision": 0, "overrides": {"demo-search": {"internal": 500}}},
        )
        assert r_get.status_code == 401
        assert r_put.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("non_admin_tier", ["internal", "external"])
async def test_non_admin_forbidden(
    monkeypatch: pytest.MonkeyPatch,
    non_admin_tier: str,
) -> None:
    app_na = _setup_admin_env(
        monkeypatch,
        role=non_admin_tier,
        catalog=_demo_catalog(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_na),
        base_url="http://127.0.0.1:8000",
    ) as client:
        hdrs = {"Authorization": "Bearer fake-session-token"}
        r_get = await client.get(
            "/api/v1/dalton/deployment-settings/connector-daily-quotas",
            headers=hdrs,
        )
        r_put = await client.put(
            "/api/v1/dalton/deployment-settings/connector-daily-quotas",
            headers=hdrs,
            json={"expected_revision": 0, "overrides": {"demo-search": {"internal": 500}}},
        )
        assert r_get.status_code == 403
        assert r_put.status_code == 403


@pytest.mark.asyncio
async def test_admin_read_write_pause_and_clear_to_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _InMemoryDeploymentSettingsDB(initial_revision=5)
    db.patch_pool(monkeypatch)
    app = _setup_admin_env(monkeypatch, role="admin", catalog=_demo_catalog())
    hdrs = {"Authorization": "Bearer admin-session-token"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8000",
    ) as client:
        # Initial GET: only quota-declaring enabled connector returned, with defaults & null overrides
        r_init = await client.get(
            "/api/v1/dalton/deployment-settings/connector-daily-quotas",
            headers=hdrs,
        )
        assert r_init.status_code == 200
        assert r_init.headers.get("cache-control") == "no-store"
        body_init = r_init.json()
        assert body_init["revision"] == 5
        assert body_init["encryption_configured"] is True
        assert body_init["connectors"] == [
            {
                "connector_id": "demo-search",
                "label_zh": "示例研报检索",
                "label_en": "Demo Research Search",
                "required_capabilities": ["alphaengine"],
                "require_all_capabilities": True,
                "default_internal": 600,
                "default_external": 300,
                "override_internal": None,
                "override_external": None,
                "effective_internal": 600,
                "effective_external": 300,
            }
        ]

        # PUT custom internal cap + pause external (0)
        r_set = await client.put(
            "/api/v1/dalton/deployment-settings/connector-daily-quotas",
            headers=hdrs,
            json={
                "expected_revision": 5,
                "overrides": {"demo-search": {"internal": 800, "external": 0}},
            },
        )
        assert r_set.status_code == 200
        assert r_set.headers.get("cache-control") == "no-store"
        body_set = r_set.json()
        assert body_set["revision"] == 6
        assert sorted(body_set["changed"]) == ["demo-search:external", "demo-search:internal"]
        assert body_set["connectors"][0]["override_internal"] == 800
        assert body_set["connectors"][0]["override_external"] == 0
        assert body_set["connectors"][0]["effective_internal"] == 800
        assert body_set["connectors"][0]["effective_external"] == 0
        assert json.loads(db.saved_blob[CONNECTOR_DAILY_QUOTA_KEY]) == {
            "demo-search": {"external": 0, "internal": 800}
        }
        assert len(db.audit_rows) == 2
        assert {row[2] for row in db.audit_rows} == {
            f"{CONNECTOR_DAILY_QUOTA_KEY}:demo-search:internal",
            f"{CONNECTOR_DAILY_QUOTA_KEY}:demo-search:external",
        }
        assert all(row[3] == "set" for row in db.audit_rows)

        # Clear internal via null -> removes internal key so resolver falls back to declared default 600
        r_clear_int = await client.put(
            "/api/v1/dalton/deployment-settings/connector-daily-quotas",
            headers=hdrs,
            json={
                "expected_revision": 6,
                "overrides": {"demo-search": {"internal": None}},
            },
        )
        assert r_clear_int.status_code == 200
        body_clear_int = r_clear_int.json()
        assert body_clear_int["revision"] == 7
        assert body_clear_int["changed"] == ["demo-search:internal"]
        assert body_clear_int["connectors"][0]["override_internal"] is None
        assert body_clear_int["connectors"][0]["effective_internal"] == 600
        assert body_clear_int["connectors"][0]["override_external"] == 0
        assert body_clear_int["connectors"][0]["effective_external"] == 0
        stored_after_partial = json.loads(db.saved_blob[CONNECTOR_DAILY_QUOTA_KEY])
        assert stored_after_partial == {"demo-search": {"external": 0}}
        spec = ConnectorDailyQuotaSpec(default_internal=600, default_external=300)
        assert (
            resolve_connector_daily_quota(
                "demo-search", "internal", spec=spec, overrides=stored_after_partial
            )
            == 600
        )
        assert (
            resolve_connector_daily_quota(
                "demo-search", "external", spec=spec, overrides=stored_after_partial
            )
            == 0
        )
        assert db.audit_rows[-1][3] == "clear"
        assert db.audit_rows[-1][4] == "saved"

        # Clear remaining external via null -> deletes the deployment_settings row cleanly
        r_clear_all = await client.put(
            "/api/v1/dalton/deployment-settings/connector-daily-quotas",
            headers=hdrs,
            json={
                "expected_revision": 7,
                "overrides": {"demo-search": {"external": None}},
            },
        )
        assert r_clear_all.status_code == 200
        assert r_clear_all.json()["revision"] == 8
        assert CONNECTOR_DAILY_QUOTA_KEY not in db.saved_blob
        assert r_clear_all.json()["connectors"][0]["override_external"] is None
        assert r_clear_all.json()["connectors"][0]["effective_external"] == 300


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_overrides",
    [
        {"demo-search": {"internal": -1}},
        {"demo-search": {"external": -100}},
        {"demo-search": {"internal": 1.5}},
        {"demo-search": {"internal": True}},
        {"demo-search": {"internal": "500"}},
        {"demo-search": {"vip": 100}},
        {"unknown-connector": {"internal": 100}},
        {"company-wiki": {"internal": 100}},  # exists in catalog, but has no daily_quota spec
        {"../escape": {"internal": 100}},
    ],
)
async def test_invalid_values_and_unknown_connectors_return_422(
    monkeypatch: pytest.MonkeyPatch,
    bad_overrides: dict[str, Any],
) -> None:
    db = _InMemoryDeploymentSettingsDB(initial_revision=2)
    db.patch_pool(monkeypatch)
    app = _setup_admin_env(monkeypatch, role="admin", catalog=_demo_catalog())
    hdrs = {"Authorization": "Bearer admin-session-token"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8000",
    ) as client:
        resp = await client.put(
            "/api/v1/dalton/deployment-settings/connector-daily-quotas",
            headers=hdrs,
            json={"expected_revision": 2, "overrides": bad_overrides},
        )
    assert resp.status_code == 422
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.json()["code"] == "validation_error"
    assert db.revision == 2
    assert db.audit_rows == []


@pytest.mark.asyncio
async def test_optimistic_lock_conflict_returns_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _InMemoryDeploymentSettingsDB(initial_revision=9)
    db.patch_pool(monkeypatch)
    app = _setup_admin_env(monkeypatch, role="admin", catalog=_demo_catalog())
    hdrs = {"Authorization": "Bearer admin-session-token"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8000",
    ) as client:
        resp = await client.put(
            "/api/v1/dalton/deployment-settings/connector-daily-quotas",
            headers=hdrs,
            json={
                "expected_revision": 4,
                "overrides": {"demo-search": {"internal": 500}},
            },
        )
    assert resp.status_code == 409
    assert resp.headers.get("cache-control") == "no-store"
    payload = resp.json()
    assert payload["code"] == "revision_conflict"
    assert payload["current_revision"] == 9
    assert payload["setting_name"] == CONNECTOR_DAILY_QUOTA_KEY
    assert db.revision == 9


@pytest.mark.asyncio
async def test_disabled_capability_hides_connector_and_rejects_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _InMemoryDeploymentSettingsDB(initial_revision=1)
    db.patch_pool(monkeypatch)
    app = _setup_admin_env(
        monkeypatch,
        role="admin",
        profile=DeploymentProfile.CORE,
        caps=frozenset(),
        catalog=_demo_catalog(),
    )
    hdrs = {"Authorization": "Bearer admin-session-token"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8000",
    ) as client:
        r_get = await client.get(
            "/api/v1/dalton/deployment-settings/connector-daily-quotas",
            headers=hdrs,
        )
        assert r_get.status_code == 200
        assert r_get.json()["connectors"] == []

        r_put = await client.put(
            "/api/v1/dalton/deployment-settings/connector-daily-quotas",
            headers=hdrs,
            json={"expected_revision": 1, "overrides": {"demo-search": {"internal": 100}}},
        )
        assert r_put.status_code == 422


def test_connector_source_meta_and_live_catalog_preserve_daily_quota() -> None:
    class _DummyQuotaConnector:
        route_id = "dummy-quota"
        server_name = "dalton_dummy_quota"
        required_capabilities = (CapabilityId.ESTIMATES,)
        require_all_capabilities = True
        external_readable = False
        label_zh = "示例源"
        label_en = "Dummy Source"
        daily_quota = ConnectorDailyQuotaSpec(default_internal=250, default_external=50)

    meta = extract_connector_source_meta(_DummyQuotaConnector)
    assert meta is not None
    assert meta.daily_quota == ConnectorDailyQuotaSpec(default_internal=250, default_external=50)

    local_empty = rsa.SourceCatalog(sources=(), federated_aliases={}, from_live_host=False)
    live = rsa._catalog_from_live_payload(
        live_sources=[
            {
                "source_id": "dummy-quota",
                "label_zh": "示例源",
                "label_en": "Dummy Source",
                "enabled": True,
                "required_capabilities": ["estimates"],
                "require_all_capabilities": True,
                "daily_quota": {"default_internal": 250, "default_external": 50},
            }
        ],
        live_aliases={},
        local_catalog=local_empty,
    )
    assert len(live.sources) == 1
    assert live.sources[0].daily_quota == ConnectorDailyQuotaSpec(
        default_internal=250, default_external=50
    )
    assert live.sources[0].required_capabilities == (CapabilityId.ESTIMATES,)
