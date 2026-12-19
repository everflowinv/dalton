"""Unit tests for atomic integration preference PATCH, epoch fence, and disconnect ledger context.

All external/service test doubles use ``create_autospec``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src.dalton.app import integrations_router as ir
from src.dalton.database import user_integrations as integrations_db
from src.dalton.database.user_integrations import (
    IntegrationRow,
    IntegrationStatus,
    LocalPurgeStatus,
    PurgeLedgerRow,
    RemoteRevokeStatus,
    TriggerReason,
)
from src.dalton.deployment_credentials.catalog import (
    GOOGLE_OAUTH_CLIENT_ID_KEY,
    GOOGLE_OAUTH_CLIENT_SECRET_KEY,
)
from src.dalton.deployment_credentials.snapshot import (
    build_snapshot,
    reset_active_snapshot_for_test,
    set_active_snapshot,
)
from src.dalton.integrations.constants import (
    GOOGLE_SCOPE_CALENDAR_EVENTS_RO,
    GOOGLE_SCOPE_CALENDAR_LIST_RO,
)
from src.dalton.services import integration_data_purge as data_purge_svc

USER_ID = "991a99ad-8ff2-4bd8-bf08-e5963a248798"
PROD_CALENDAR_ID = "prod-earnings-cal@group.calendar.google.com"
CLIENT_ID = "123456-test.apps.googleusercontent.com"
CLIENT_SECRET = "g-secret-do-not-leak-999"
ACCESS_TOKEN = "ya29.secret-token-do-not-leak-888"
REFRESH_TOKEN = "1//secret-refresh-do-not-leak-777"
PROD_GOOGLE_SUB = "sub-prod-user-1"


def _make_integration_row(
    *,
    user_id: str = USER_ID,
    provider: str = "google",
    service: str = "calendar",
    scopes: str = f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS_RO}",
    primary_calendar_id: str = "",
    provider_email: str = "user@example.test",
    provider_account_id: str = PROD_GOOGLE_SUB,
    auth_epoch: int = 1,
    status: IntegrationStatus = IntegrationStatus.CONNECTED,
    write_authorized: bool | None = None,
) -> IntegrationRow:
    now = datetime.now(UTC)
    prefs: dict[str, Any] = {}
    if primary_calendar_id:
        prefs["primary_calendar_id"] = primary_calendar_id
    if write_authorized is not None:
        prefs["calendar_write_authorized"] = write_authorized
    return IntegrationRow(
        user_id=user_id,
        provider=provider,
        service=service,
        oauth_client_id=CLIENT_ID,
        provider_account_id=provider_account_id,
        provider_union_id=None,
        provider_email=provider_email,
        granted_scopes=scopes,
        auth_epoch=auth_epoch,
        authorized_at=now,
        token_generation=1,
        status=status,
        refresh_inflight_gen=None,
        refresh_started_at=None,
        expires_at=now + timedelta(hours=1),
        last_refresh_at=now,
        needs_reauth_at=None,
        last_error_code=None,
        reauth_notified_at=None,
        preferences=prefs,
        has_access_token=True,
        has_refresh_token=True,
        created_at=now,
        updated_at=now,
        access_token=ACCESS_TOKEN,
        refresh_token=REFRESH_TOKEN,
    )


def _install_google_creds(monkeypatch: pytest.MonkeyPatch) -> None:
    set_active_snapshot(
        build_snapshot(
            revision=1,
            rows={
                GOOGLE_OAUTH_CLIENT_ID_KEY: CLIENT_ID,
                GOOGLE_OAUTH_CLIENT_SECRET_KEY: CLIENT_SECRET,
            },
        )
    )
    monkeypatch.setenv("PUBLIC_APP_URL", "https://dalton.everflowinv.com")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "unit-test-encryption-key-0123456789")
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    monkeypatch.setenv("DALTON_CAP_GOOGLE_CALENDAR", "1")
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "1")
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.delenv("DALTON_PROFILE", raising=False)


def _make_integrations_app(user_id: str) -> FastAPI:
    app = FastAPI()
    app.include_router(ir.router)

    async def _fake_session() -> ir.IntegrationSessionContext:
        return ir.IntegrationSessionContext(
            user_id=user_id,
            auth_mode="oss",
            session_id=None,
            user_email=f"{user_id}@example.test",
        )

    app.dependency_overrides[ir.require_integration_web_session] = _fake_session
    return app


@pytest.fixture(autouse=True)
def _reset_creds_and_snapshots():
    reset_active_snapshot_for_test()
    yield
    reset_active_snapshot_for_test()


def test_patch_calendar_preferences_atomic_epoch_fence_and_rejects_retired_tracker_calendar_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_google_creds(monkeypatch)
    row = _make_integration_row(user_id=USER_ID, primary_calendar_id="", write_authorized=True, auth_epoch=5)
    updated_row = _make_integration_row(
        user_id=USER_ID,
        primary_calendar_id="primary",
        write_authorized=False,
        auth_epoch=5,
    )

    monkeypatch.setattr(
        integrations_db,
        "get_connection",
        create_autospec(integrations_db.get_connection, return_value=row),
    )
    patch_spy = create_autospec(integrations_db.patch_connection_preferences, return_value=updated_row)
    monkeypatch.setattr(integrations_db, "patch_connection_preferences", patch_spy)

    client = TestClient(_make_integrations_app(USER_ID))

    # Retired tracker_calendar_id field is rejected by extra="forbid"
    resp_retired = client.patch(
        "/api/v1/dalton/integrations/google/calendar",
        json={"tracker_calendar_id": PROD_CALENDAR_ID},
    )
    assert resp_retired.status_code == 422
    assert patch_spy.await_count == 0

    resp_ok = client.patch(
        "/api/v1/dalton/integrations/google/calendar",
        json={"primary_calendar_id": "primary"},
    )
    assert resp_ok.status_code == 200
    assert resp_ok.json()["connection"]["preferences"]["primary_calendar_id"] == "primary"
    assert resp_ok.json()["connection"]["preferences"]["calendar_write_authorized"] is False
    assert patch_spy.await_count == 1
    call_kw = patch_spy.call_args.kwargs
    assert call_kw["patch"] == {"primary_calendar_id": "primary"}
    assert "calendar_write_authorized" not in call_kw["patch"]
    assert call_kw["expected_auth_epoch"] == 5
    assert call_kw["expected_oauth_client_id"] == row.oauth_client_id
    assert call_kw["expected_provider_account_id"] == row.provider_account_id

    patch_spy.return_value = None
    resp_conflict = client.patch(
        "/api/v1/dalton/integrations/google/calendar",
        json={"primary_calendar_id": "primary"},
    )
    assert resp_conflict.status_code == 409
    assert resp_conflict.json()["code"] == "integration_epoch_revoked"


@pytest.mark.asyncio
async def test_disconnect_ledger_records_personal_earnings_calendar_binding_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.services import user_integrations_lifecycle as lc_svc

    bound_cal = "personal-bound-cal@group.calendar.google.com"
    auto_id = str(uuid4())
    tid = str(uuid4())
    captured_ledgers: list[dict[str, Any]] = []

    def _build_ledger_row(kwargs: dict[str, Any]) -> PurgeLedgerRow:
        now = datetime.now(UTC)
        return PurgeLedgerRow(
            purge_id=str(kwargs["purge_id"]),
            user_id=str(kwargs["user_id"]),
            provider=str(kwargs["provider"]),
            service=kwargs["service"],
            oauth_client_id=str(kwargs["oauth_client_id"]),
            provider_account_id=str(kwargs["provider_account_id"]),
            auth_epoch_upto=int(kwargs["auth_epoch_upto"]),
            trigger_reason=str(kwargs["trigger_reason"]),
            local_purge_status=LocalPurgeStatus(kwargs["local_purge_status"]),
            purged_max_turn_by_thread=dict(kwargs["purged_max_turn_by_thread"]),
            tracker_reconcile_needed=bool(kwargs.get("tracker_reconcile_needed", False)),
            local_completed_at=None,
            remote_revoke_status=RemoteRevokeStatus(kwargs["remote_revoke_status"]),
            has_revoke_token=False,
            retry_count=0,
            next_retry_at=None,
            last_remote_error=None,
            remote_completed_at=None,
            disconnected_at=now,
            completed_at=None,
        )

    async def _fake_insert_ledger(**kwargs: Any) -> PurgeLedgerRow:
        captured_ledgers.append(kwargs)
        return _build_ledger_row(kwargs)

    monkeypatch.setattr(
        integrations_db,
        "insert_purge_ledger",
        create_autospec(integrations_db.insert_purge_ledger, side_effect=_fake_insert_ledger),
    )

    class _FakePhase1Cursor:
        def __init__(self) -> None:
            self._sql = ""

        async def __aenter__(self) -> _FakePhase1Cursor:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, _params: Any = None) -> None:
            self._sql = sql

        async def fetchall(self) -> list[dict[str, Any]]:
            if "FROM dalton_thread_integration_touches" in self._sql:
                return [{"thread_id": tid, "first_touched_turn_index": 2, "max_touched_turn_index": 4}]
            return []

        async def fetchone(self) -> dict[str, Any] | None:
            if "FROM conversation_threads" in self._sql:
                return {"personal_purged_turn_ranges": [], "metadata": {}}
            if "AS max_turn" in self._sql:
                return {"max_turn": 5}
            return None

    class _FakePhase1Conn:
        def cursor(self, **_kw: Any) -> _FakePhase1Cursor:
            return _FakePhase1Cursor()

    _, affected = await lc_svc._lock_and_register_phase1_tx(
        _FakePhase1Conn(),
        user_id=USER_ID,
        provider="google",
        service="calendar",
        oauth_client_id=CLIENT_ID,
        provider_account_id=PROD_GOOGLE_SUB,
        auth_epoch_upto=9,
        trigger_reason=TriggerReason.USER_DISCONNECT,
        remote_revoke_status=RemoteRevokeStatus.NOT_APPLICABLE,
        encrypted_revoke_token=None,
        tracker_context={
            "tracker_calendar_id": bound_cal,
            "provider": "google",
            "automation_id": auto_id,
        },
    )
    assert affected == {tid: {"min_turn": 2, "max_turn": 5}}
    assert integrations_db.TRACKER_CONTEXT_LEDGER_KEY not in affected
    assert len(captured_ledgers) == 1
    stored_map = captured_ledgers[0]["purged_max_turn_by_thread"]
    assert stored_map[integrations_db.TRACKER_CONTEXT_LEDGER_KEY] == {
        "tracker_calendar_id": bound_cal,
        "provider": "google",
        "automation_id": auto_id,
    }

    ledger_with_cal = _build_ledger_row(captured_ledgers[0])
    assert ledger_with_cal.tracker_calendar_id == bound_cal

    class _EmptyTouchesCursor:
        async def __aenter__(self) -> _EmptyTouchesCursor:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, _sql: str, _params: Any = None) -> None:
            return None

        async def fetchall(self) -> list[dict[str, Any]]:
            return []

    class _EmptyTouchesConn:
        def cursor(self, **_kw: Any) -> _EmptyTouchesCursor:
            return _EmptyTouchesCursor()

    @asynccontextmanager
    async def _fake_get_db() -> Any:
        yield _EmptyTouchesConn()

    monkeypatch.setattr(data_purge_svc, "get_db_connection", _fake_get_db)
    resolved = await data_purge_svc._resolve_thread_ranges(ledger_with_cal)
    assert resolved == {tid: (2, 5)}
    assert integrations_db.TRACKER_CONTEXT_LEDGER_KEY not in resolved

    _, affected_no_cal = await lc_svc._lock_and_register_phase1_tx(
        _FakePhase1Conn(),
        user_id=USER_ID,
        provider="google",
        service="calendar",
        oauth_client_id=CLIENT_ID,
        provider_account_id=PROD_GOOGLE_SUB,
        auth_epoch_upto=10,
        trigger_reason=TriggerReason.USER_DISCONNECT,
        remote_revoke_status=RemoteRevokeStatus.NOT_APPLICABLE,
        encrypted_revoke_token=None,
        tracker_context=None,
    )
    assert affected_no_cal == {tid: {"min_turn": 2, "max_turn": 5}}
    ledger_without_cal = _build_ledger_row(captured_ledgers[1])
    assert integrations_db.TRACKER_CONTEXT_LEDGER_KEY not in ledger_without_cal.purged_max_turn_by_thread
    assert ledger_without_cal.tracker_calendar_id is None
