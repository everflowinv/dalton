"""Unit tests for Dalton team connectors core (Step 1).

Covers:
- Visibility & tier matrix (admin/internal/external/company/LOCAL_DEV_USER_ID/removed/OSS).
- Strict manifest & external-override parsing (7 exact fields, tc-<24 hex>, corrupt JSON fails).
- 10s monotonic-fenced cache with no stale fallback on errors and invalidation hook.
- Single-snapshot shared credential verification before header decryption.
- Transactional writer (`mutate_team_connectors`) reusing advisory lock, expected_revision,
  audit table, and HMAC fingerprint.
- Pre-decrypt filtering in `read_deployment_settings` and `store.write_settings`
  (preserving legacy Firecrawl slot >= 17 cleanup).
- `write_research_source_overrides` skips research host for tc-only updates and publishes.
- Empty manifest parity for member listing and computer org digest.

Test doubles use `unittest.mock.create_autospec`.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.config.env import LOCAL_DEV_USER_ID
from src.dalton import access_tiers, research_source_access as rsa
from src.dalton import team_connectors as tc
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.deployment_credentials import hooks as dc_hooks
from src.dalton.deployment_credentials import store as dc_store
from src.dalton.services import member_removal_state as removal_state
from src.dalton.deployment_credentials.store import (
    DeploymentSettingConflictError,
    _ADVISORY_LOCK_KEY,
    _secret_fingerprint,
)
from src.dalton.research_host.external_access import (
    RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
    parse_overrides_json,
)
from src.server.database import deployment_settings as ds_db
from src.server.services import mcp_config, org_connectors, platform_client
from src.server.services.org_connectors import CredentialRefused, CredentialUnavailable
from src.server.services.setup_settings import apply as setup_apply
from src.server.services.setup_settings import catalog as setup_catalog
from src.server.services.setup_settings import environment as setup_env
from src.server.services.setup_settings import follow as setup_follow
from src.server.utils import api as auth_api

_ORIG_GET_DB_CONNECTION = tc.get_db_connection
_ORIG_PLATFORM_GATING_ACTIVE = platform_client.platform_gating_active
_ORIG_GET_REMOVAL_STATE = removal_state.get_user_active_removal_state
_ORIG_CLASSIFY_OWNER_TIER = access_tiers.classify_owner_tier
_ORIG_ENCRYPTION_CONFIGURED = tc.encryption_configured
_ORIG_GET_ENCRYPTION_KEY = tc.get_encryption_key
_ORIG_DECRYPT_ROWS = dc_store._decrypt_rows_in_transaction
_ORIG_TRY_ENSURE_CATALOG = dc_store.dc_catalog.try_ensure_team_catalog_loaded_for_deployment_credentials
_ORIG_AGGREGATE_WORKER_STATE = dc_store.aggregate_worker_applied_state
_ORIG_SETUP_REFRESH = setup_apply.refresh
_ORIG_PUBLISH_CHANGED = setup_follow.publish_changed
_ORIG_BUMP_WS_VERSION = rsa._bump_workspaces_mcp_config_version
_ORIG_NOTIFY_RESEARCH_HOST = rsa.notify_research_host_external_access_refresh

ADMIN_ID = "11111111-1111-4111-8111-111111111111"
INTERNAL_ID = "22222222-2222-4222-8222-222222222222"
EXTERNAL_ID = "33333333-3333-4333-8333-333333333333"
REMOVED_ID = "44444444-4444-4444-8444-444444444444"
UNKNOWN_ID = "55555555-5555-4555-8555-555555555555"

ID_SHARED = "tc-0123456789abcdef01234567"
ID_MEMBER = "tc-fedcba9876543210fedcba98"
ID_DISABLED = "tc-aaaaaaaaaaaaaaaaaaaaaaaa"
ID_BROKER = "tc-bbbbbbbbbbbbbbbbbbbbbbbb"

REC_SHARED = tc.TeamConnectorRecord(
    id=ID_SHARED,
    name="crm",
    url="https://crm.example.test/mcp",
    auth="shared",
    enabled=True,
    description="Team CRM",
    connector_revision=2,
)
REC_MEMBER = tc.TeamConnectorRecord(
    id=ID_MEMBER,
    name="wiki",
    url="https://wiki.example.test/mcp",
    auth="member",
    enabled=True,
    description="Team Wiki",
    connector_revision=1,
)
REC_DISABLED = tc.TeamConnectorRecord(
    id=ID_DISABLED,
    name="legacy",
    url="https://legacy.example.test/mcp",
    auth="shared",
    enabled=False,
    description="Disabled connector",
    connector_revision=1,
)
REC_BROKER = tc.TeamConnectorRecord(
    id=ID_BROKER,
    name="broker",
    url="https://agent.robinhood.com/mcp/trading",
    auth="shared",
    enabled=True,
    description="Broker host",
    connector_revision=1,
)


@pytest.fixture(autouse=True)
def _reset_tc_cache() -> None:
    tc.invalidate_team_connectors_cache()


def _enable_multiuser(monkeypatch: pytest.MonkeyPatch, mode: str = "local") -> None:
    monkeypatch.setattr(auth_api, "HOST_MODE", "oss")
    monkeypatch.setattr(
        platform_client,
        "platform_gating_active",
        create_autospec(_ORIG_PLATFORM_GATING_ACTIVE, return_value=False),
    )
    monkeypatch.setenv("DALTON_AUTH_MODE", mode)


def _wire_tier(
    monkeypatch: pytest.MonkeyPatch,
    tiers: dict[str, str | Exception],
    *,
    removals: dict[str, tuple[str | None, str | None] | Exception] | None = None,
) -> None:
    async def _fake_removal(uid: str, *, conn: Any = None, bypass_cache: bool = False):
        _ = (conn, bypass_cache)
        if removals and uid in removals:
            val = removals[uid]
            if isinstance(val, Exception):
                raise val
            return val
        return None, None

    async def _fake_tier(owner_id: str, *, conn: Any = None, bypass_cache: bool = False):
        _ = (conn, bypass_cache)
        val = tiers.get(owner_id, "unknown")
        if isinstance(val, Exception):
            raise val
        return val

    monkeypatch.setattr(
        removal_state,
        "get_user_active_removal_state",
        create_autospec(_ORIG_GET_REMOVAL_STATE, side_effect=_fake_removal),
    )
    monkeypatch.setattr(
        access_tiers,
        "classify_owner_tier",
        create_autospec(_ORIG_CLASSIFY_OWNER_TIER, side_effect=_fake_tier),
    )


class _ScriptedCursor:
    def __init__(
        self,
        handler: Any,
        executed: list[tuple[str, Any]],
    ) -> None:
        self._handler = handler
        self._executed = executed
        self._rows: list[Any] = []

    async def __aenter__(self) -> "_ScriptedCursor":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    async def execute(self, sql: str, params: Any = None) -> None:
        self._executed.append((sql, params))
        res = self._handler(sql, params)
        self._rows = list(res) if res is not None else []

    async def fetchall(self) -> list[Any]:
        return list(self._rows)

    async def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None


class _ScriptedConn:
    def __init__(self, handler: Any, executed: list[tuple[str, Any]]) -> None:
        self._handler = handler
        self._executed = executed

    @asynccontextmanager
    async def transaction(self) -> Any:
        yield

    def cursor(self) -> _ScriptedCursor:
        return _ScriptedCursor(self._handler, self._executed)


def _patch_tc_db(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
    *,
    enc_configured: bool = True,
    enc_key: str = "test-enc-key",
) -> list[tuple[str, Any]]:
    executed: list[tuple[str, Any]] = []

    @asynccontextmanager
    async def _conn(conn=None):
        yield _ScriptedConn(handler, executed)

    monkeypatch.setattr(tc, "get_db_connection", create_autospec(_ORIG_GET_DB_CONNECTION, side_effect=_conn))
    monkeypatch.setattr(
        tc,
        "encryption_configured",
        create_autospec(_ORIG_ENCRYPTION_CONFIGURED, return_value=enc_configured),
    )
    monkeypatch.setattr(
        tc,
        "get_encryption_key",
        create_autospec(_ORIG_GET_ENCRYPTION_KEY, return_value=enc_key),
    )
    return executed


def _manifest_and_overrides_handler(
    rows_by_name: dict[str, str],
    *,
    fail_on_key: dict[str, Exception] | None = None,
):
    def _handler(sql: str, params: Any) -> list[tuple[Any, ...]] | None:
        if "SET LOCAL" in sql or "SET TRANSACTION" in sql:
            return []
        if "pgp_sym_decrypt" in sql and "WHERE name IN" in sql:
            names = list(params[1:])
            out = []
            for name in names:
                if fail_on_key and name in fail_on_key:
                    raise fail_on_key[name]
                if name in rows_by_name:
                    out.append((name, rows_by_name[name]))
            return out
        if "pgp_sym_decrypt" in sql and "WHERE name =" in sql:
            name = params[1]
            if fail_on_key and name in fail_on_key:
                raise fail_on_key[name]
            if name in rows_by_name:
                return [(name, rows_by_name[name])] if "SELECT name," in sql else [(rows_by_name[name],)]
            return []
        raise AssertionError(f"Unexpected SQL: {sql} params={params}")

    return _handler


# ---------------------------------------------------------------------------
# 1. Visibility & tier matrix
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_visibility_matrix_for_tiers_and_inactive_accounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_multiuser(monkeypatch)
    _wire_tier(
        monkeypatch,
        {
            ADMIN_ID: "admin",
            INTERNAL_ID: "internal",
            EXTERNAL_ID: "external",
            UNKNOWN_ID: "unknown",
        },
        removals={REMOVED_ID: ("phase1", "internal")},
    )
    manifest = tc.serialize_team_connectors_json(
        (REC_SHARED, REC_MEMBER, REC_DISABLED, REC_BROKER)
    )
    overrides = json.dumps({ID_MEMBER: True, ID_SHARED: False, ID_DISABLED: True})
    executed = _patch_tc_db(
        monkeypatch,
        _manifest_and_overrides_handler(
            {
                tc.TEAM_CONNECTORS_KEY: manifest,
                RESEARCH_SOURCE_EXTERNAL_READABLE_KEY: overrides,
            }
        ),
    )

    assert org_connectors.org_connectors_enabled() is True

    # Admin & internal see all enabled non-broker connectors (ignoring external switch).
    admin_list = await org_connectors.org_connectors_for(ADMIN_ID)
    internal_list = await org_connectors.org_connectors_for(INTERNAL_ID)
    assert [c.id for c in admin_list] == [ID_SHARED, ID_MEMBER]
    assert [c.id for c in internal_list] == [ID_SHARED, ID_MEMBER]
    assert admin_list[0].revision == "2"

    # External sees only enabled connectors with external switch True.
    external_list = await org_connectors.org_connectors_for(EXTERNAL_ID)
    assert [c.id for c in external_list] == [ID_MEMBER]

    # System account, LOCAL_DEV_USER_ID, removed member return ().
    assert await org_connectors.org_connectors_for(COMPANY_SYSTEM_USER_ID) == ()
    assert await org_connectors.org_connectors_for(LOCAL_DEV_USER_ID) == ()
    assert await org_connectors.org_connectors_for(REMOVED_ID) == ()

    # Unknown tier returns None.
    assert await org_connectors.org_connectors_for(UNKNOWN_ID) is None

    # Only one manifest query hit the DB (cache reused across admin/internal/external)
    # and no credential header rows were touched.
    selects = [sql for sql, _ in executed if "pgp_sym_decrypt" in sql]
    assert len(selects) == 1
    assert all(tc.TEAM_CONNECTOR_HEADERS_PREFIX not in str(p) for _, p in executed)

    # Single-user OSS mode returns ().
    monkeypatch.setenv("DALTON_AUTH_MODE", "off")
    assert await tc.team_connectors_for_user(ADMIN_ID) == ()


@pytest.mark.asyncio
async def test_empty_manifest_matches_baseline_listing_and_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_multiuser(monkeypatch)
    _wire_tier(monkeypatch, {INTERNAL_ID: "internal"})
    _patch_tc_db(monkeypatch, _manifest_and_overrides_handler({}))

    assert await org_connectors.org_connectors_for(INTERNAL_ID) == ()
    assert await org_connectors.current_org_digest(INTERNAL_ID) == ""
    assert await mcp_config.member_listing(INTERNAL_ID) == []


# ---------------------------------------------------------------------------
# 2. Failure semantics, strict parsing, and 10s no-stale cache
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_rows",
    [
        {tc.TEAM_CONNECTORS_KEY: "{not-json"},
        {tc.TEAM_CONNECTORS_KEY: json.dumps({"not": "a list"})},
        {
            tc.TEAM_CONNECTORS_KEY: json.dumps(
                [{**REC_SHARED.to_dict(), "extra": "forbidden"}]
            )
        },
        {
            tc.TEAM_CONNECTORS_KEY: json.dumps(
                [{k: v for k, v in REC_SHARED.to_dict().items() if k != "description"}]
            )
        },
        {
            tc.TEAM_CONNECTORS_KEY: json.dumps(
                [{**REC_SHARED.to_dict(), "id": "bad-id"}]
            )
        },
        {
            tc.TEAM_CONNECTORS_KEY: json.dumps(
                [{**REC_SHARED.to_dict(), "connector_revision": True}]
            )
        },
        {
            tc.TEAM_CONNECTORS_KEY: json.dumps(
                [{**REC_SHARED.to_dict(), "url": "http://insecure.example.test/mcp"}]
            )
        },
        {RESEARCH_SOURCE_EXTERNAL_READABLE_KEY: "{corrupt-overrides"},
        {RESEARCH_SOURCE_EXTERNAL_READABLE_KEY: json.dumps(["not-a-dict"])},
        {RESEARCH_SOURCE_EXTERNAL_READABLE_KEY: json.dumps({ID_SHARED: "yes"})},
    ],
)
async def test_corrupt_manifest_or_overrides_returns_none_and_is_not_cached(
    monkeypatch: pytest.MonkeyPatch,
    bad_rows: dict[str, str],
) -> None:
    _enable_multiuser(monkeypatch)
    _wire_tier(monkeypatch, {INTERNAL_ID: "internal"})
    executed = _patch_tc_db(monkeypatch, _manifest_and_overrides_handler(bad_rows))

    assert await tc.team_connectors_for_user(INTERNAL_ID) is None
    assert await tc.team_connectors_for_user(INTERNAL_ID) is None
    selects = [sql for sql, _ in executed if "pgp_sym_decrypt" in sql]
    assert len(selects) == 2


@pytest.mark.asyncio
async def test_tier_and_removal_errors_return_none_without_db_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_multiuser(monkeypatch)
    executed = _patch_tc_db(monkeypatch, _manifest_and_overrides_handler({}))

    _wire_tier(monkeypatch, {INTERNAL_ID: "internal"}, removals={INTERNAL_ID: RuntimeError("db down")})
    assert await tc.team_connectors_for_user(INTERNAL_ID) is None

    _wire_tier(monkeypatch, {INTERNAL_ID: RuntimeError("role db down")})
    assert await tc.team_connectors_for_user(INTERNAL_ID) is None

    assert executed == []


@pytest.mark.asyncio
async def test_cache_expires_after_10s_never_serves_stale_and_clears_on_refresh_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_multiuser(monkeypatch)
    _wire_tier(monkeypatch, {INTERNAL_ID: "internal"})

    now = [100.0]
    cache = tc._TeamConnectorsCache(ttl_s=10.0, clock=lambda: now[0])
    monkeypatch.setattr(tc, "_TEAM_CONNECTORS_CACHE", cache)

    should_fail = [False]
    calls = [0]

    async def _loader() -> tc.TeamConnectorsSnapshot:
        calls[0] += 1
        if should_fail[0]:
            raise RuntimeError("boom")
        return tc.TeamConnectorsSnapshot(connectors=(REC_SHARED,), external_overrides={})

    monkeypatch.setattr(tc, "_load_manifest_and_overrides_from_db", _loader)

    first = await tc.team_connectors_for_user(INTERNAL_ID)
    assert first is not None and [c.id for c in first] == [ID_SHARED]
    assert calls[0] == 1

    # Inside 10s TTL -> cache hit.
    now[0] = 109.5
    second = await tc.team_connectors_for_user(INTERNAL_ID)
    assert second is not None and calls[0] == 1

    # Past 10s TTL + reload failure -> returns None (NOT stale value) and doesn't cache error.
    now[0] = 110.5
    should_fail[0] = True
    assert await tc.team_connectors_for_user(INTERNAL_ID) is None
    assert calls[0] == 2

    # Next attempt retries immediately because error was not cached.
    should_fail[0] = False
    third = await tc.team_connectors_for_user(INTERNAL_ID)
    assert third is not None and calls[0] == 3

    # Upstream refresh hook clears team connectors cache even when `changed` is empty.
    await dc_hooks.on_deployment_settings_refreshed(set(), {}, 42)
    fourth = await tc.team_connectors_for_user(INTERNAL_ID)
    assert fourth is not None and calls[0] == 4


@pytest.mark.asyncio
async def test_cache_monotonic_fence_blocks_stale_in_flight_write() -> None:
    now = [10.0]
    cache = tc._TeamConnectorsCache(ttl_s=10.0, clock=lambda: now[0])
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_loader() -> tc.TeamConnectorsSnapshot:
        started.set()
        await release.wait()
        return tc.TeamConnectorsSnapshot(connectors=(REC_SHARED,), external_overrides={})

    task = asyncio.create_task(cache.get_or_none(_slow_loader))
    await started.wait()
    now[0] = 11.0
    cache.invalidate()
    release.set()
    await task

    fresh = tc.TeamConnectorsSnapshot(connectors=(REC_MEMBER,), external_overrides={})

    async def _fresh_loader() -> tc.TeamConnectorsSnapshot:
        return fresh

    got = await cache.get_or_none(_fresh_loader)
    assert got == fresh


# ---------------------------------------------------------------------------
# 3. shared_credential verification before decryption
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shared_credential_checks_before_decrypting_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_multiuser(monkeypatch)
    _wire_tier(
        monkeypatch,
        {
            INTERNAL_ID: "internal",
            EXTERNAL_ID: "external",
            UNKNOWN_ID: "unknown",
        },
        removals={REMOVED_ID: ("phase1", "internal")},
    )
    conn_shared = REC_SHARED.to_org_connector()
    hkey = tc.header_setting_key(ID_SHARED)
    manifest_enabled = tc.serialize_team_connectors_json((REC_SHARED,))
    manifest_disabled = tc.serialize_team_connectors_json((replace(REC_SHARED, enabled=False),))
    manifest_member = tc.serialize_team_connectors_json((replace(REC_SHARED, auth="member"),))

    def _assert_no_header_decrypt(executed: list[tuple[str, Any]]) -> None:
        assert not any(
            "pgp_sym_decrypt" in sql and params and hkey in params
            for sql, params in executed
        )

    # Disabled connector -> CredentialRefused, zero header decrypt.
    executed = _patch_tc_db(
        monkeypatch,
        _manifest_and_overrides_handler({tc.TEAM_CONNECTORS_KEY: manifest_disabled, hkey: '{"Authorization":"Bearer s"}'}),
    )
    with pytest.raises(CredentialRefused):
        await org_connectors.shared_credential(INTERNAL_ID, conn_shared, method="tools/list", tool=None)
    _assert_no_header_decrypt(executed)

    # URL mismatch -> CredentialRefused, zero header decrypt.
    executed = _patch_tc_db(
        monkeypatch,
        _manifest_and_overrides_handler({tc.TEAM_CONNECTORS_KEY: manifest_enabled, hkey: '{"Authorization":"Bearer s"}'}),
    )
    with pytest.raises(CredentialRefused):
        await tc.read_shared_connector_headers(INTERNAL_ID, replace(conn_shared, url="https://other.example.test/mcp"))
    _assert_no_header_decrypt(executed)

    # Auth mismatch (stored=member or requested=member) -> CredentialRefused, zero header decrypt.
    executed = _patch_tc_db(
        monkeypatch,
        _manifest_and_overrides_handler({tc.TEAM_CONNECTORS_KEY: manifest_member, hkey: '{"Authorization":"Bearer s"}'}),
    )
    with pytest.raises(CredentialRefused):
        await tc.read_shared_connector_headers(INTERNAL_ID, conn_shared)
    _assert_no_header_decrypt(executed)

    executed = _patch_tc_db(
        monkeypatch,
        _manifest_and_overrides_handler({tc.TEAM_CONNECTORS_KEY: manifest_enabled, hkey: '{"Authorization":"Bearer s"}'}),
    )
    with pytest.raises(CredentialRefused):
        await tc.read_shared_connector_headers(INTERNAL_ID, replace(conn_shared, auth="member"))
    _assert_no_header_decrypt(executed)

    # External switch off -> CredentialRefused, zero header decrypt.
    executed = _patch_tc_db(
        monkeypatch,
        _manifest_and_overrides_handler(
            {
                tc.TEAM_CONNECTORS_KEY: manifest_enabled,
                RESEARCH_SOURCE_EXTERNAL_READABLE_KEY: json.dumps({ID_SHARED: False}),
                hkey: '{"Authorization":"Bearer s"}',
            }
        ),
    )
    with pytest.raises(CredentialRefused):
        await tc.read_shared_connector_headers(EXTERNAL_ID, conn_shared)
    _assert_no_header_decrypt(executed)

    # Removed member -> CredentialRefused, zero DB queries.
    executed = _patch_tc_db(monkeypatch, _manifest_and_overrides_handler({}))
    with pytest.raises(CredentialRefused):
        await tc.read_shared_connector_headers(REMOVED_ID, conn_shared)
    assert executed == []

    # Unknown tier -> CredentialUnavailable, zero DB queries.
    executed = _patch_tc_db(monkeypatch, _manifest_and_overrides_handler({}))
    with pytest.raises(CredentialUnavailable):
        await tc.read_shared_connector_headers(UNKNOWN_ID, conn_shared)
    assert executed == []

    # DB failure on manifest -> CredentialUnavailable.
    _patch_tc_db(
        monkeypatch,
        _manifest_and_overrides_handler(
            {},
            fail_on_key={tc.TEAM_CONNECTORS_KEY: RuntimeError("db error")},
        ),
    )
    with pytest.raises(CredentialUnavailable):
        await tc.read_shared_connector_headers(INTERNAL_ID, conn_shared)

    # Happy path strips RESERVED_HEADERS and lowercases header names.
    _patch_tc_db(
        monkeypatch,
        _manifest_and_overrides_handler(
            {
                tc.TEAM_CONNECTORS_KEY: manifest_enabled,
                RESEARCH_SOURCE_EXTERNAL_READABLE_KEY: json.dumps({ID_SHARED: True}),
                hkey: json.dumps({"Authorization": "Bearer secret", "Host": "evil.example", "MCP-Session-Id": "bad"}),
            }
        ),
    )
    headers = await tc.read_shared_connector_headers(EXTERNAL_ID, conn_shared)
    assert headers == {"authorization": "Bearer secret"}


# ---------------------------------------------------------------------------
# 4. Pre-decrypt filtering in read_deployment_settings & store.write_settings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_deployment_settings_skips_team_connectors_and_keeps_setup_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hkey = tc.header_setting_key(ID_SHARED)
    ns_key = next(iter(setup_catalog.SANDBOX_NAMESPACES.values()))
    all_rows = {
        "FMP_API_KEY": "fmp-val",
        "MONID_API_KEY": "monid-val",
        setup_catalog.COMPLETED_SETTING: "true",
        ns_key: "ns-val",
        tc.TEAM_CONNECTORS_KEY: "[]",
        hkey: '{"Authorization":"secret"}',
    }
    decrypted_names: list[str] = []

    def _handler(sql: str, params: Any):
        if params is None:
            return [(k,) for k in sorted(all_rows)]
        name = params[1]
        decrypted_names.append(name)
        return [(all_rows[name],)]

    @asynccontextmanager
    async def _conn(conn=None):
        yield _ScriptedConn(_handler, [])

    monkeypatch.setattr(ds_db, "get_db_connection", create_autospec(_ORIG_GET_DB_CONNECTION, side_effect=_conn))
    monkeypatch.setattr(ds_db, "encryption_configured", create_autospec(ds_db.encryption_configured, return_value=True))
    monkeypatch.setattr(ds_db, "get_encryption_key", create_autospec(ds_db.get_encryption_key, return_value="k"))

    result = await ds_db.read_deployment_settings()
    assert tc.TEAM_CONNECTORS_KEY not in decrypted_names
    assert hkey not in decrypted_names
    assert result["MONID_API_KEY"] == "monid-val"
    assert result[setup_catalog.COMPLETED_SETTING] == "true"
    assert result[ns_key] == "ns-val"
    assert result["FMP_API_KEY"] == "fmp-val"


@pytest.mark.asyncio
async def test_write_settings_filters_decrypt_names_but_deletes_legacy_firecrawl_slot_17(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hkey = tc.header_setting_key(ID_SHARED)
    existing_table = [
        tc.TEAM_CONNECTORS_KEY,
        hkey,
        "FIRECRAWL_API_KEY",
        "FIRECRAWL_API_KEY_17",
    ]
    deleted_names: list[str] = []

    def _handler(sql: str, params: Any):
        if "pg_advisory_xact_lock" in sql:
            return []
        if "SELECT revision FROM dalton_deployment_settings_meta" in sql:
            return [(3,)]
        if "SELECT name FROM deployment_settings" in sql:
            return [(name,) for name in existing_table]
        if "DELETE FROM deployment_settings WHERE name = %s" in sql:
            deleted_names.append(params[0])
            return []
        if "INSERT INTO deployment_settings" in sql or "UPDATE dalton_deployment_settings_meta" in sql or "INSERT INTO dalton_deployment_settings_audit" in sql:
            return []
        return []

    @asynccontextmanager
    async def _conn(conn=None):
        yield _ScriptedConn(_handler, [])

    decrypt_spy = create_autospec(_ORIG_DECRYPT_ROWS, return_value=({"FIRECRAWL_API_KEY": "fc-old"}, set()))
    monkeypatch.setattr(dc_store, "get_db_connection", create_autospec(_ORIG_GET_DB_CONNECTION, side_effect=_conn))
    monkeypatch.setattr(dc_store, "_decrypt_rows_in_transaction", decrypt_spy)
    monkeypatch.setattr(dc_store, "encryption_configured", create_autospec(dc_store.encryption_configured, return_value=True))
    monkeypatch.setattr(dc_store, "get_encryption_key", create_autospec(dc_store.get_encryption_key, return_value="k"))
    monkeypatch.setattr(setup_env, "_snapshot", create_autospec(setup_env._snapshot, return_value={}))
    monkeypatch.setattr(setup_env, "set_outside_app", create_autospec(setup_env.set_outside_app, return_value=False))
    monkeypatch.setattr(
        dc_store.dc_catalog,
        "try_ensure_team_catalog_loaded_for_deployment_credentials",
        create_autospec(_ORIG_TRY_ENSURE_CATALOG, return_value=(None, True)),
    )
    monkeypatch.setattr(
        dc_store,
        "aggregate_worker_applied_state",
        create_autospec(_ORIG_AGGREGATE_WORKER_STATE, return_value=(4, False)),
    )
    monkeypatch.setattr(setup_apply, "refresh", create_autospec(_ORIG_SETUP_REFRESH, return_value={}))
    monkeypatch.setattr(setup_follow, "publish_changed", create_autospec(_ORIG_PUBLISH_CHANGED))

    result = await dc_store.write_settings(
        {},
        expected_revision=3,
        actor_user_id=ADMIN_ID,
        key_pools={
            "firecrawl_keys": [{"value": "fc-new-key-123456"}],
        },
    )
    assert result.revision == 4
    decrypted_arg = decrypt_spy.await_args.args[2]
    assert tc.TEAM_CONNECTORS_KEY not in decrypted_arg
    assert hkey not in decrypted_arg
    assert "FIRECRAWL_API_KEY_17" not in decrypted_arg
    assert "FIRECRAWL_API_KEY_17" in deleted_names
    assert tc.TEAM_CONNECTORS_KEY not in deleted_names
    assert hkey not in deleted_names


# ---------------------------------------------------------------------------
# 5. Transactional writer & research-sources hook
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mutate_team_connectors_atomic_lock_revision_and_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enc_key = "enc-secret-key"
    stored: dict[str, str] = {}
    audit_rows: list[tuple[Any, ...]] = []
    revision = [5]

    def _handler(sql: str, params: Any):
        if "pg_advisory_xact_lock" in sql:
            assert params == (_ADVISORY_LOCK_KEY,)
            return []
        if "SELECT revision FROM dalton_deployment_settings_meta" in sql:
            return [(revision[0],)]
        if "pgp_sym_decrypt" in sql:
            name = params[1]
            return [(stored[name],)] if name in stored else []
        if "WHERE name = ANY(%s)" in sql:
            return [(k,) for k in params[0] if k in stored]
        if "INSERT INTO deployment_settings" in sql:
            stored[params[0]] = params[1]
            return []
        if "DELETE FROM deployment_settings WHERE name = %s" in sql:
            stored.pop(params[0], None)
            return []
        if "UPDATE dalton_deployment_settings_meta" in sql:
            revision[0] = params[0]
            return []
        if "INSERT INTO dalton_deployment_settings_audit" in sql:
            audit_rows.append(params)
            return []
        raise AssertionError(f"Unexpected SQL: {sql} params={params}")

    _patch_tc_db(monkeypatch, _handler, enc_key=enc_key)
    publish_spy = create_autospec(_ORIG_PUBLISH_CHANGED)
    monkeypatch.setattr(setup_follow, "publish_changed", publish_spy)

    # Wrong expected_revision -> revision_conflict.
    with pytest.raises(DeploymentSettingConflictError) as exc_info:
        await tc.mutate_team_connectors(
            expected_revision=4,
            actor_user_id=ADMIN_ID,
            merge_fn=lambda recs, ov: tc.TeamConnectorMutation(connectors=recs),
        )
    assert exc_info.value.code == "revision_conflict"
    assert exc_info.value.current_revision == 5

    # Create shared connector + headers + external flag in one transaction.
    res = await tc.mutate_team_connectors(
        expected_revision=5,
        actor_user_id=ADMIN_ID,
        client_ip="127.0.0.1",
        merge_fn=lambda _recs, _ov: tc.TeamConnectorMutation(
            connectors=(REC_SHARED,),
            header_changes={ID_SHARED: {"Authorization": "Bearer top-secret"}},
            external_updates={ID_SHARED: True},
        ),
    )
    assert res.revision == 6
    assert res.changed is True
    assert publish_spy.await_count == 1
    assert tc.TEAM_CONNECTORS_KEY in stored
    hkey = tc.header_setting_key(ID_SHARED)
    expected_headers_json = json.dumps(
        {"authorization": "Bearer top-secret"}, sort_keys=True, separators=(",", ":")
    )
    assert stored[hkey] == expected_headers_json
    assert json.loads(stored[RESEARCH_SOURCE_EXTERNAL_READABLE_KEY]) == {ID_SHARED: True}

    by_setting = {row[2]: row for row in audit_rows}
    assert by_setting[f"{tc.TEAM_CONNECTORS_KEY}:{ID_SHARED}"][5] == (
        f"id={ID_SHARED},auth=shared,enabled=true,rev=2"
    )
    assert by_setting[hkey][5] == _secret_fingerprint(enc_key, expected_headers_json)
    assert "top-secret" not in str(audit_rows)

    # Delete connector clears manifest, headers row, and external override together.
    audit_rows.clear()
    res2 = await tc.mutate_team_connectors(
        expected_revision=6,
        actor_user_id=ADMIN_ID,
        merge_fn=lambda _recs, _ov: tc.TeamConnectorMutation(
            connectors=(),
            header_changes={ID_SHARED: None},
            clear_external_ids=(ID_SHARED,),
        ),
    )
    assert res2.revision == 7
    assert stored == {}
    assert {row[3] for row in audit_rows} == {"clear"}


@pytest.mark.asyncio
async def test_write_research_source_overrides_skips_host_for_tc_only_and_publishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored: dict[str, str] = {}
    revision = [1]

    def _handler(sql: str, params: Any):
        if "pg_advisory_xact_lock" in sql or "SET LOCAL" in sql:
            return []
        if "SELECT revision FROM dalton_deployment_settings_meta" in sql:
            return [(revision[0],)]
        if "pgp_sym_decrypt" in sql:
            return [(stored[params[1]],)] if params[1] in stored else []
        if "INSERT INTO deployment_settings" in sql:
            stored[params[0]] = params[1]
            return []
        if "DELETE FROM deployment_settings" in sql:
            stored.pop(params[0], None)
            return []
        if "UPDATE dalton_deployment_settings_meta" in sql:
            revision[0] = params[0]
            return []
        if "INSERT INTO dalton_deployment_settings_audit" in sql:
            return []
        return []

    @asynccontextmanager
    async def _conn(conn=None):
        yield _ScriptedConn(_handler, [])

    monkeypatch.setattr(rsa, "get_db_connection", create_autospec(_ORIG_GET_DB_CONNECTION, side_effect=_conn))
    monkeypatch.setattr(rsa, "encryption_configured", create_autospec(rsa.encryption_configured, return_value=True))
    monkeypatch.setattr(rsa, "get_encryption_key", create_autospec(rsa.get_encryption_key, return_value="k"))
    monkeypatch.setattr(rsa, "_bump_workspaces_mcp_config_version", create_autospec(_ORIG_BUMP_WS_VERSION))
    notify_spy = create_autospec(_ORIG_NOTIFY_RESEARCH_HOST, return_value=True)
    publish_spy = create_autospec(_ORIG_PUBLISH_CHANGED)
    invalidate_spy = create_autospec(tc.invalidate_team_connectors_cache)
    monkeypatch.setattr(rsa, "notify_research_host_external_access_refresh", notify_spy)
    monkeypatch.setattr(setup_follow, "publish_changed", publish_spy)
    monkeypatch.setattr(tc, "invalidate_team_connectors_cache", invalidate_spy)

    # tc- only change: skip research host notify, clear team connector cache, publish_changed().
    await rsa.write_research_source_overrides(
        {ID_SHARED: True},
        expected_revision=1,
        actor_user_id=ADMIN_ID,
    )
    notify_spy.assert_not_awaited()
    invalidate_spy.assert_called_once()
    publish_spy.assert_awaited_once()

    # Non-tc change: notify research host, do not invalidate/publish team connectors.
    notify_spy.reset_mock()
    invalidate_spy.reset_mock()
    publish_spy.reset_mock()
    await rsa.write_research_source_overrides(
        {"company-wiki": True},
        expected_revision=2,
        actor_user_id=ADMIN_ID,
    )
    notify_spy.assert_awaited_once()
    invalidate_spy.assert_not_called()
    publish_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_mutate_team_connectors_guards_credentials_and_auto_cleans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hkey = tc.header_setting_key(ID_SHARED)
    stored: dict[str, str] = {
        tc.TEAM_CONNECTORS_KEY: tc.serialize_team_connectors_json((REC_SHARED,)),
        hkey: '{"authorization":"Bearer old"}',
        RESEARCH_SOURCE_EXTERNAL_READABLE_KEY: json.dumps({ID_SHARED: True}),
    }
    executed: list[tuple[str, Any]] = []
    revision = [1]

    def _handler(sql: str, params: Any):
        if "pg_advisory_xact_lock" in sql:
            return []
        if "SELECT revision FROM dalton_deployment_settings_meta" in sql:
            return [(revision[0],)]
        if "pgp_sym_decrypt" in sql:
            name = params[1]
            return [(stored[name],)] if name in stored else []
        if "WHERE name = ANY(%s)" in sql:
            return [(k,) for k in params[0] if k in stored]
        if "INSERT INTO deployment_settings" in sql:
            stored[params[0]] = params[1]
            return []
        if "DELETE FROM deployment_settings WHERE name = %s" in sql:
            stored.pop(params[0], None)
            return []
        if "UPDATE dalton_deployment_settings_meta" in sql:
            revision[0] = params[0]
            return []
        if "INSERT INTO dalton_deployment_settings_audit" in sql:
            return []
        raise AssertionError(f"Unexpected SQL: {sql} params={params}")

    @asynccontextmanager
    async def _conn(conn=None):
        yield _ScriptedConn(_handler, executed)

    monkeypatch.setattr(tc, "get_db_connection", create_autospec(_ORIG_GET_DB_CONNECTION, side_effect=_conn))
    monkeypatch.setattr(tc, "encryption_configured", create_autospec(_ORIG_ENCRYPTION_CONFIGURED, return_value=True))
    monkeypatch.setattr(tc, "get_encryption_key", create_autospec(_ORIG_GET_ENCRYPTION_KEY, return_value="k"))
    monkeypatch.setattr(setup_follow, "publish_changed", create_autospec(_ORIG_PUBLISH_CHANGED))

    # 1a. Changing URL on shared connector without new headers raises ValueError with zero writes.
    with pytest.raises(ValueError, match="shared connector requires credentials"):
        await tc.mutate_team_connectors(
            expected_revision=1,
            actor_user_id=ADMIN_ID,
            merge_fn=lambda _recs, _ov: tc.TeamConnectorMutation(
                connectors=(replace(REC_SHARED, url="https://moved.example.test/mcp"),),
            ),
        )
    assert not any(
        kw in sql.upper()
        for sql, _ in executed
        for kw in ("INSERT INTO", "DELETE FROM", "UPDATE DALTON_DEPLOYMENT_SETTINGS_META")
    )

    # 1b. Non-None header_changes for a non-shared record raises ValueError with zero writes.
    executed.clear()
    with pytest.raises(ValueError, match="header update requires a shared connector"):
        await tc.mutate_team_connectors(
            expected_revision=1,
            actor_user_id=ADMIN_ID,
            merge_fn=lambda _recs, _ov: tc.TeamConnectorMutation(
                connectors=(replace(REC_SHARED, auth="member"),),
                header_changes={ID_SHARED: {"Authorization": "Bearer nope"}},
            ),
        )
    assert not any(
        kw in sql.upper()
        for sql, _ in executed
        for kw in ("INSERT INTO", "DELETE FROM", "UPDATE DALTON_DEPLOYMENT_SETTINGS_META")
    )

    # 1c. Switching shared -> member auto-deletes credential row without caller passing None.
    res_member = await tc.mutate_team_connectors(
        expected_revision=1,
        actor_user_id=ADMIN_ID,
        merge_fn=lambda _recs, _ov: tc.TeamConnectorMutation(
            connectors=(replace(REC_SHARED, auth="member"),),
        ),
    )
    assert res_member.changed is True
    assert hkey not in stored

    # Restore shared row & header for deletion check.
    stored[tc.TEAM_CONNECTORS_KEY] = tc.serialize_team_connectors_json((REC_SHARED,))
    stored[hkey] = '{"authorization":"Bearer old"}'
    stored[RESEARCH_SOURCE_EXTERNAL_READABLE_KEY] = json.dumps({ID_SHARED: True})
    revision[0] = 3

    # 1d. Deleting shared connector auto-deletes header row and external override.
    res_del = await tc.mutate_team_connectors(
        expected_revision=3,
        actor_user_id=ADMIN_ID,
        merge_fn=lambda _recs, _ov: tc.TeamConnectorMutation(connectors=()),
    )
    assert res_del.changed is True
    assert stored == {}


@pytest.mark.asyncio
async def test_mutate_team_connectors_order_only_change_skips_manifest_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored: dict[str, str] = {
        tc.TEAM_CONNECTORS_KEY: tc.serialize_team_connectors_json((REC_SHARED, REC_MEMBER)),
    }
    executed: list[tuple[str, Any]] = []

    def _handler(sql: str, params: Any):
        if "pg_advisory_xact_lock" in sql:
            return []
        if "SELECT revision FROM dalton_deployment_settings_meta" in sql:
            return [(4,)]
        if "pgp_sym_decrypt" in sql:
            name = params[1]
            return [(stored[name],)] if name in stored else []
        raise AssertionError(f"Unexpected write SQL: {sql} params={params}")

    @asynccontextmanager
    async def _conn(conn=None):
        yield _ScriptedConn(_handler, executed)

    monkeypatch.setattr(tc, "get_db_connection", create_autospec(_ORIG_GET_DB_CONNECTION, side_effect=_conn))
    monkeypatch.setattr(tc, "encryption_configured", create_autospec(_ORIG_ENCRYPTION_CONFIGURED, return_value=True))
    monkeypatch.setattr(tc, "get_encryption_key", create_autospec(_ORIG_GET_ENCRYPTION_KEY, return_value="k"))
    res_order = await tc.mutate_team_connectors(
        expected_revision=4,
        actor_user_id=ADMIN_ID,
        merge_fn=lambda _recs, _ov: tc.TeamConnectorMutation(
            connectors=(REC_MEMBER, REC_SHARED),
        ),
    )
    assert res_order.changed is False
    assert res_order.revision == 4
    assert not any("INSERT INTO" in sql.upper() for sql, _ in executed)


@pytest.mark.asyncio
async def test_cache_loaded_at_uses_read_started_at() -> None:
    now = [10.0]
    cache = tc._TeamConnectorsCache(ttl_s=10.0, clock=lambda: now[0])
    calls = [0]

    async def _slow_loader() -> tc.TeamConnectorsSnapshot:
        calls[0] += 1
        now[0] += 5.0
        return tc.TeamConnectorsSnapshot(connectors=(REC_SHARED,), external_overrides={})

    await cache.get_or_none(_slow_loader)
    assert calls[0] == 1
    assert now[0] == 15.0

    # At t=20.1 (> read_started_at=10.0 + ttl=10.0), entry is already expired.
    now[0] = 20.1
    await cache.get_or_none(_slow_loader)
    assert calls[0] == 2


@pytest.mark.asyncio
async def test_load_without_encryption_key_checks_manifest_existence_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    has_manifest = [False]

    def _handler(sql: str, params: Any):
        if "SET LOCAL" in sql:
            return []
        assert "pgp_sym_decrypt" not in sql
        assert params == (tc.TEAM_CONNECTORS_KEY,)
        return [(1,)] if has_manifest[0] else []

    executed = _patch_tc_db(monkeypatch, _handler, enc_configured=False)
    empty = await tc._load_manifest_and_overrides_from_db()
    assert empty.connectors == ()
    assert dict(empty.external_overrides) == {}
    assert any("SET LOCAL" in sql for sql, _ in executed)

    has_manifest[0] = True
    with pytest.raises(RuntimeError, match="BYOK_ENCRYPTION_KEY"):
        await tc._load_manifest_and_overrides_from_db()


def test_parse_overrides_json_strict_and_lenient() -> None:
    assert parse_overrides_json(None, strict=True) == {}
    assert parse_overrides_json(json.dumps({ID_SHARED: True}), strict=True) == {ID_SHARED: True}
    for bad in ("", "   ", "{bad", '["x"]', json.dumps({ID_SHARED: "yes"})):
        with pytest.raises(ValueError):
            parse_overrides_json(bad, strict=True)
    # Lenient default remains unchanged.
    assert parse_overrides_json("", strict=False) == {}
    assert parse_overrides_json("{bad") == {}
    assert parse_overrides_json(json.dumps({ID_SHARED: "yes"})) == {}
