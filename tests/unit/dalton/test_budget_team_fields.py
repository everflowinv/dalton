"""Budget page: who may write team fields, and personal daily caps that follow the team default."""

from __future__ import annotations

from contextlib import ExitStack, asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, create_autospec, patch

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from starlette.requests import Request

import src.dalton.app.router as dalton_router
import src.dalton.budget.service as budget_service
import src.dalton.deployment_credentials.auth as deployment_auth
from src.dalton.app.router import BudgetSettingsUpdateRequest, update_budget_endpoint

AUTH = "src.dalton.deployment_credentials.auth"


def _request(headers: dict[str, str] | None = None) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "method": "PUT", "path": "/", "headers": raw, "state": {}})


def _bearer(token: str = "web-session-jwt") -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def _patches(stack: ExitStack, *, catalog_admin: bool, auth_enabled: bool = True) -> Any:
    """Supabase login mode (or no login); the cached role says admin, the live check says ``catalog_admin``."""
    stack.enter_context(patch("src.dalton.settings.is_dalton_auth_enabled", return_value=auth_enabled))
    stack.enter_context(
        patch("src.dalton.settings.is_dalton_single_user_oss_mode", return_value=not auth_enabled)
    )
    from src.dalton import access_tiers

    stack.enter_context(
        patch(
            "src.dalton.access_tiers.is_admin_user",
            new=create_autospec(access_tiers.is_admin_user, side_effect=AsyncMock(return_value=True)),
        )
    )
    stack.enter_context(patch(f"{AUTH}.get_dalton_auth_mode", return_value="supabase"))
    stack.enter_context(
        patch(
            f"{AUTH}.verify_dalton_bearer",
            new=create_autospec(
                deployment_auth.verify_dalton_bearer,
                side_effect=AsyncMock(return_value=SimpleNamespace(user_id="u-1")),
            ),
        )
    )
    stack.enter_context(
        patch(
            f"{AUTH}.is_catalog_admin_async",
            new=create_autospec(
                deployment_auth.is_catalog_admin_async,
                side_effect=AsyncMock(return_value=catalog_admin),
            ),
        )
    )
    stack.enter_context(
        patch(
            f"{AUTH}.admit_caller",
            new=create_autospec(deployment_auth.admit_caller, side_effect=AsyncMock(return_value=None)),
        )
    )
    save = create_autospec(
        budget_service.save_budget_settings,
        side_effect=AsyncMock(return_value={"ok": True}),
    )
    stack.enter_context(patch.object(dalton_router, "save_budget_settings", save))
    return save


TEAM_BODIES = [
    {"new_member_daily_cap_usd": 30.0},
    {"company_unattended_cash_daily_cap_usd": 5.0},
    {"internal_notional_daily_cap_usd": 120.0},
    {"external_notional_daily_cap_usd": 250.0},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", TEAM_BODIES)
@pytest.mark.parametrize(
    ("headers", "token"),
    [
        ({"X-Service-Token": "svc"}, None),  # internal service identity
        ({}, "lac1_computer_cli_token"),  # computer CLI token
    ],
)
async def test_team_fields_refuse_non_web_session_callers(payload, headers, token) -> None:
    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=True)
        with pytest.raises(HTTPException) as exc:
            await update_budget_endpoint(
                BudgetSettingsUpdateRequest(**payload),
                "u-1",
                _request(headers),
                _bearer(token) if token else None,
            )
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "session_auth_required"
    save.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", TEAM_BODIES)
async def test_team_fields_refuse_non_admin_session_despite_cached_admin_role(payload) -> None:
    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=False)
        with pytest.raises(HTTPException) as exc:
            await update_budget_endpoint(
                BudgetSettingsUpdateRequest(**payload), "u-1", _request(), _bearer()
            )
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "admin_required"
    save.assert_not_called()


@pytest.mark.asyncio
async def test_team_fields_saved_from_admin_session() -> None:
    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=True)
        out = await update_budget_endpoint(
            BudgetSettingsUpdateRequest(new_member_daily_cap_usd=30.0),
            "u-1",
            _request(),
            _bearer(),
        )
    assert out == {"ok": True}
    assert save.call_args.kwargs["new_member_daily_cap_usd"] == 30.0


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", TEAM_BODIES)
@pytest.mark.parametrize(
    ("headers", "token", "caller_auth"),
    [
        ({"X-Service-Token": "svc"}, None, None),  # internal service identity
        ({}, "lac1_computer_cli_token", None),  # computer CLI token
        ({}, None, "service"),  # resolver marked the caller as a service
    ],
)
async def test_team_fields_without_login_refuse_non_owner_callers(
    payload, headers, token, caller_auth
) -> None:
    from src.server.utils.api import note_caller

    request = _request(headers)
    if caller_auth:
        note_caller(request, "u-1", caller_auth)
    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=False, auth_enabled=False)
        with pytest.raises(HTTPException) as exc:
            await update_budget_endpoint(
                BudgetSettingsUpdateRequest(**payload),
                "u-1",
                request,
                _bearer(token) if token else None,
            )
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "session_auth_required"
    save.assert_not_called()


@pytest.mark.asyncio
async def test_team_fields_without_login_saved_from_local_owner() -> None:
    from src.server.utils.api import note_caller

    request = _request()
    note_caller(request, "local-dev-user", "session")
    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=False, auth_enabled=False)
        await update_budget_endpoint(
            BudgetSettingsUpdateRequest(new_member_daily_cap_usd=30.0),
            "local-dev-user",
            request,
            None,
        )
    assert save.call_args.kwargs["new_member_daily_cap_usd"] == 30.0


@pytest.mark.asyncio
async def test_personal_fields_need_no_admin_session() -> None:
    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=False)
        await update_budget_endpoint(
            BudgetSettingsUpdateRequest(default_task_cap_usd=2.0),
            "u-1",
            _request({"X-Service-Token": "svc"}),
            None,
        )
    assert save.call_args.kwargs["default_task_cap_usd"] == 2.0


# --- personal daily cap follows the team default ------------------------------


def _fake_db(
    monkeypatch: pytest.MonkeyPatch,
    rows: dict[str, dict[str, Any]],
    team_cap: list[Decimal | None],
    *,
    notional_defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """In-memory ``dalton_budget_config`` rows and saved team defaults with real tx rollback."""
    from psycopg import AsyncConnection

    from src.dalton.budget.team_defaults import NOTIONAL_CAP_UNSET

    stored_notional: dict[str, Any] = (
        notional_defaults
        if notional_defaults is not None
        else {"internal": NOTIONAL_CAP_UNSET, "external": NOTIONAL_CAP_UNSET}
    )
    tx_log: dict[str, Any] = {"tx_entries": 0, "rollbacks": 0, "write_conns": []}

    fake_conn = create_autospec(AsyncConnection, instance=True)

    @asynccontextmanager
    async def _tx():
        tx_log["tx_entries"] += 1
        rows_snap = {k: dict(v) for k, v in rows.items()}
        team_snap = list(team_cap)
        notional_snap = dict(stored_notional)
        try:
            yield fake_conn
        except BaseException:
            tx_log["rollbacks"] += 1
            rows.clear()
            rows.update(rows_snap)
            team_cap[:] = team_snap
            stored_notional.clear()
            stored_notional.update(notional_snap)
            raise

    fake_conn.transaction.side_effect = _tx

    @asynccontextmanager
    async def _yield_conn(conn: Any = None):
        yield fake_conn if conn is None else conn

    async def _fetch(conn: Any, user_id: str) -> dict[str, Any] | None:
        return rows.get(user_id)

    async def _upsert(
        user_id,
        daily_cap_usd,
        default_task_cap_usd,
        unattended_cash_daily_cap_usd=budget_service._UNSET,
        notional_daily_cap_usd=budget_service._UNSET,
        personal_api_daily_cap_usd=budget_service._UNSET,
        *,
        conn=None,
    ):
        tx_log["write_conns"].append(("upsert", user_id, conn))
        # Same contract as the SQL: unsent fields keep the saved value (NULL on a new row).
        row = rows.setdefault(
            user_id,
            {
                "user_id": user_id,
                "daily_cap_usd": None,
                "notional_daily_cap_usd": None,
                "personal_api_daily_cap_usd": None,
                "default_task_cap_usd": None,
                "unattended_cash_daily_cap_usd": None,
            },
        )
        for name, value in (
            ("daily_cap_usd", daily_cap_usd),
            ("notional_daily_cap_usd", notional_daily_cap_usd),
            ("personal_api_daily_cap_usd", personal_api_daily_cap_usd),
            ("default_task_cap_usd", default_task_cap_usd),
            ("unattended_cash_daily_cap_usd", unattended_cash_daily_cap_usd),
        ):
            if value is not budget_service._UNSET:
                row[name] = value
        return dict(row)

    async def _team(conn: Any) -> Decimal | None:
        return team_cap[0]

    async def _write_team(cap_usd: Any, *, actor_user_id: str, conn: Any = None) -> None:
        _ = actor_user_id
        tx_log["write_conns"].append(("new_member", conn))
        team_cap[0] = None if cap_usd is None else Decimal(str(cap_usd))

    async def _read_notional(conn: Any, tier: str) -> Any:
        return stored_notional.get(tier, NOTIONAL_CAP_UNSET)

    async def _write_notional(
        tier: str, cap_usd: Any, *, actor_user_id: str, conn: Any = None
    ) -> None:
        _ = actor_user_id
        tx_log["write_conns"].append((f"notional:{tier}", conn))
        stored_notional[tier] = None if cap_usd is None else Decimal(str(cap_usd))

    monkeypatch.setattr(
        budget_service,
        "get_db_connection",
        create_autospec(budget_service.get_db_connection, side_effect=_yield_conn),
    )
    monkeypatch.setattr(
        budget_service, "fetch_budget_config", create_autospec(budget_service.fetch_budget_config, side_effect=_fetch)
    )
    monkeypatch.setattr(
        budget_service, "upsert_budget_config", create_autospec(budget_service.upsert_budget_config, side_effect=_upsert)
    )
    monkeypatch.setattr(
        budget_service,
        "read_team_new_member_daily_cap",
        create_autospec(budget_service.read_team_new_member_daily_cap, side_effect=_team),
    )
    monkeypatch.setattr(
        budget_service,
        "write_team_new_member_daily_cap",
        create_autospec(budget_service.write_team_new_member_daily_cap, side_effect=_write_team),
    )
    monkeypatch.setattr(
        budget_service,
        "read_team_notional_daily_cap",
        create_autospec(budget_service.read_team_notional_daily_cap, side_effect=_read_notional),
    )
    monkeypatch.setattr(
        budget_service,
        "write_team_notional_daily_cap",
        create_autospec(budget_service.write_team_notional_daily_cap, side_effect=_write_notional),
    )
    monkeypatch.setattr(
        budget_service,
        "list_task_caps",
        create_autospec(budget_service.list_task_caps, side_effect=AsyncMock(return_value=[])),
    )
    return tx_log


@pytest.mark.asyncio
async def test_member_saving_only_task_cap_keeps_following_team_default(monkeypatch) -> None:
    rows: dict[str, dict[str, Any]] = {}
    team_cap = [Decimal("40")]
    _fake_db(monkeypatch, rows, team_cap)

    await budget_service.save_budget_settings("m-1", default_task_cap_usd=3.0)
    assert rows["m-1"]["daily_cap_usd"] is None
    assert rows["m-1"]["default_task_cap_usd"] == Decimal("3.0")
    await budget_service.save_budget_settings("m-1", unattended_cash_daily_cap_usd=1.0)
    assert rows["m-1"]["daily_cap_usd"] is None

    await budget_service.save_budget_settings("m-2", daily_cap_usd=25.0)
    # A later save of another field leaves the personal daily cap as set.
    await budget_service.save_budget_settings("m-2", default_task_cap_usd=2.0)
    assert rows["m-2"]["daily_cap_usd"] == Decimal("25.0")

    cfg = await budget_service.resolve_user_budget_config(object(), "m-1")
    assert cfg["daily_cap_usd"] == Decimal("40") and cfg["configured"] is True
    assert cfg["default_task_cap_usd"] == Decimal("3.0")

    # The admin changes the team default: m-1 follows, m-2 keeps the cap they set.
    team_cap[0] = Decimal("55")
    assert (await budget_service.resolve_user_budget_config(object(), "m-1"))["daily_cap_usd"] == Decimal("55")
    assert (await budget_service.resolve_user_budget_config(object(), "m-2"))["daily_cap_usd"] == Decimal("25.0")

    # No team value and no dalton.yaml default: the empty cap fails closed at $0.
    team_cap[0] = None
    monkeypatch.setattr(
        budget_service.get_dalton_settings().budget, "default_daily_cap_usd", None, raising=False
    )
    cfg = await budget_service.resolve_user_budget_config(object(), "m-1")
    assert cfg["daily_cap_usd"] == Decimal("0") and cfg["configured"] is False


@pytest.mark.asyncio
async def test_explicit_null_clears_personal_daily_cap_and_follows_team_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows: dict[str, dict[str, Any]] = {}
    team_cap: list[Decimal | None] = [Decimal("40")]
    _fake_db(monkeypatch, rows, team_cap)

    # First verify router distinguishes explicit null from omitted field in single-user OSS mode.
    from src.server.utils.api import note_caller

    oss_request = _request()
    note_caller(oss_request, "local-dev-user", "session")
    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=False, auth_enabled=False)
        await update_budget_endpoint(
            BudgetSettingsUpdateRequest.model_validate({"daily_cap_usd": None}),
            "m-2",
            oss_request,
            None,
        )
        assert save.call_args.kwargs["daily_cap_usd"] is None
        assert save.call_args.kwargs["notional_daily_cap_usd"] is budget_service._UNSET

        await update_budget_endpoint(
            BudgetSettingsUpdateRequest.model_validate({"default_task_cap_usd": 3.0}),
            "m-2",
            oss_request,
            None,
        )
        assert save.call_args.kwargs["daily_cap_usd"] is budget_service._UNSET
        assert save.call_args.kwargs["notional_daily_cap_usd"] is budget_service._UNSET

    # Service layer: save personal cap, then clear it with explicit None.
    await budget_service.save_budget_settings("m-2", daily_cap_usd=25.0)
    assert rows["m-2"]["daily_cap_usd"] == Decimal("25.0")
    budget_service.read_team_new_member_daily_cap.reset_mock()
    loaded_personal = await budget_service.get_budget_settings("m-2")
    assert loaded_personal["daily_cap_usd"] == 25.0
    assert loaded_personal["team_default_daily_cap_usd"] == 40.0
    # Team default is resolved once per GET even when personal cap is set.
    assert budget_service.read_team_new_member_daily_cap.await_count == 1

    budget_service.read_team_new_member_daily_cap.reset_mock()
    cleared = await budget_service.save_budget_settings("m-2", daily_cap_usd=None)
    assert rows["m-2"]["daily_cap_usd"] is None
    assert cleared["daily_cap_usd"] is None
    assert cleared["team_default_daily_cap_usd"] == 40.0
    assert cleared["configured"] is True
    assert budget_service.read_team_new_member_daily_cap.await_count == 1

    cfg = await budget_service.resolve_user_budget_config(object(), "m-2")
    assert cfg["daily_cap_usd"] == Decimal("40") and cfg["configured"] is True

    # Follow subsequent team default changes after clearing personal cap.
    team_cap[0] = Decimal("60")
    cfg_after = await budget_service.resolve_user_budget_config(object(), "m-2")
    assert cfg_after["daily_cap_usd"] == Decimal("60")


@pytest.mark.asyncio
async def test_budget_save_errors_return_structured_code_without_raw_exception_text() -> None:
    from src.dalton.deployment_credentials.store import (
        DeploymentSettingEncryptionUnavailableError,
    )

    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=True)
        save.side_effect = AsyncMock(side_effect=ValueError("secret internal stack hint"))
        with pytest.raises(HTTPException) as exc:
            await update_budget_endpoint(
                BudgetSettingsUpdateRequest(default_task_cap_usd=10.0),
                "u-1",
                _request(),
                _bearer(),
            )
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "invalid_budget_value"
    assert "secret internal stack hint" not in str(exc.value.detail)

    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=True)
        save.side_effect = AsyncMock(
            side_effect=DeploymentSettingEncryptionUnavailableError("missing key detail")
        )
        with pytest.raises(HTTPException) as exc:
            await update_budget_endpoint(
                BudgetSettingsUpdateRequest(new_member_daily_cap_usd=30.0),
                "u-1",
                _request(),
                _bearer(),
            )
    assert exc.value.status_code == 503
    assert exc.value.detail["code"] == "encryption_key_unconfigured"
    assert "missing key detail" not in str(exc.value.detail)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"daily_cap_usd": 20.0},
        {"daily_cap_usd": None},
        {"notional_daily_cap_usd": 50.0},
        {"notional_daily_cap_usd": None},
    ],
)
async def test_multi_user_personal_budget_put_refuses_daily_limits_with_403(
    payload: dict[str, Any],
) -> None:
    """In multi-user mode, personal PUT /api/v1/dalton/budget rejects both daily limits with 403 admin_required."""
    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=True, auth_enabled=True)
        with pytest.raises(HTTPException) as exc:
            await update_budget_endpoint(
                BudgetSettingsUpdateRequest.model_validate(payload),
                "u-1",
                _request(),
                _bearer(),
            )
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "admin_required"
    save.assert_not_called()


@pytest.mark.asyncio
async def test_single_user_oss_budget_put_allows_owner_session_and_refuses_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-user OSS mode allows local owner web session to set daily_cap_usd and notional_daily_cap_usd,
    refuses non-web callers, and get_budget_settings exposes notional_daily_cap_usd and admission_floor_usd."""
    from src.dalton.budget_constants import BUDGET_ADMISSION_FLOOR_USD
    from src.server.utils.api import note_caller

    # Non-web caller in single-user OSS mode is refused with 403 session_auth_required
    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=False, auth_enabled=False)
        with pytest.raises(HTTPException) as exc:
            await update_budget_endpoint(
                BudgetSettingsUpdateRequest(notional_daily_cap_usd=15.0),
                "local-dev-user",
                _request({"X-Service-Token": "svc"}),
                None,
            )
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "session_auth_required"
    save.assert_not_called()

    # Local owner web session succeeds
    owner_req = _request()
    note_caller(owner_req, "local-dev-user", "session")
    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=False, auth_enabled=False)
        await update_budget_endpoint(
            BudgetSettingsUpdateRequest(daily_cap_usd=25.0, notional_daily_cap_usd=80.0),
            "local-dev-user",
            owner_req,
            None,
        )
    assert save.call_args.kwargs["daily_cap_usd"] == 25.0
    assert save.call_args.kwargs["notional_daily_cap_usd"] == 80.0

    # Service layer round-trip for notional_daily_cap_usd and admission_floor_usd
    rows: dict[str, dict[str, Any]] = {}
    team_cap: list[Decimal] = [Decimal("40")]
    _fake_db(monkeypatch, rows, team_cap)

    saved = await budget_service.save_budget_settings("m-1", notional_daily_cap_usd=12.5)
    assert saved["notional_daily_cap_usd"] == 12.5
    assert saved["admission_floor_usd"] == float(BUDGET_ADMISSION_FLOOR_USD)
    assert rows["m-1"]["notional_daily_cap_usd"] == Decimal("12.5")

    cleared = await budget_service.save_budget_settings("m-1", notional_daily_cap_usd=None)
    assert cleared["notional_daily_cap_usd"] is None
    assert rows["m-1"]["notional_daily_cap_usd"] is None


@pytest.mark.asyncio
async def test_shared_daily_cap_validation_and_personal_route_422(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared normalize_daily_cap_usd quantizes to 6 decimals and rejects overflow and underflow with 422."""
    from src.dalton.budget.service import (
        BudgetCapValidationError,
        normalize_daily_cap_usd,
    )
    from src.server.utils.api import note_caller

    assert normalize_daily_cap_usd(None, field_name="daily_cap_usd", is_set=False) is budget_service._UNSET
    assert normalize_daily_cap_usd(None, field_name="daily_cap_usd", is_set=True) is None
    assert normalize_daily_cap_usd(0.0, field_name="daily_cap_usd") == Decimal("0.000000")
    assert normalize_daily_cap_usd(0.0123456, field_name="daily_cap_usd") == Decimal("0.012346")

    with pytest.raises(BudgetCapValidationError) as exc_small:
        normalize_daily_cap_usd(0.0000004, field_name="notional_daily_cap_usd")
    assert exc_small.value.code == "budget_cap_too_small"
    assert exc_small.value.message == (
        "notional_daily_cap_usd is below the minimum of $0.000001."
    )

    for huge in (999999.9999999, 1e22, 1e308):
        with pytest.raises(BudgetCapValidationError) as exc_large:
            normalize_daily_cap_usd(huge, field_name="daily_cap_usd")
        assert exc_large.value.code == "budget_cap_too_large"

    for invalid in (False, -1, float("inf"), float("nan")):
        with pytest.raises(BudgetCapValidationError) as exc_invalid:
            normalize_daily_cap_usd(invalid, field_name="daily_cap_usd")
        assert exc_invalid.value.code == "invalid_budget_value"

    # Personal PUT /budget in single-user OSS mode surfaces BudgetCapValidationError as HTTP 422
    rows: dict[str, dict[str, Any]] = {}
    _fake_db(monkeypatch, rows, [Decimal("40")])
    owner_req = _request()
    note_caller(owner_req, "local-dev-user", "session")
    with ExitStack() as stack:
        _patches(stack, catalog_admin=False, auth_enabled=False)
        stack.enter_context(
            patch.object(dalton_router, "save_budget_settings", budget_service.save_budget_settings)
        )
        with pytest.raises(HTTPException) as exc_422_small:
            await update_budget_endpoint(
                BudgetSettingsUpdateRequest(daily_cap_usd=0.0000004),
                "local-dev-user",
                owner_req,
                None,
            )
        assert exc_422_small.value.status_code == 422
        assert exc_422_small.value.detail == {
            "code": "budget_cap_too_small",
            "message": "daily_cap_usd is below the minimum of $0.000001.",
        }

        for huge in (1_000_000.0, 1e22, 1e308):
            with pytest.raises(HTTPException) as exc_422_large:
                await update_budget_endpoint(
                    BudgetSettingsUpdateRequest(notional_daily_cap_usd=huge),
                    "local-dev-user",
                    owner_req,
                    None,
                )
            assert exc_422_large.value.status_code == 422
            assert exc_422_large.value.detail["code"] == "budget_cap_too_large"

        for bad in (False, -1):
            with pytest.raises(HTTPException) as exc_422_bad:
                await update_budget_endpoint(
                    BudgetSettingsUpdateRequest(daily_cap_usd=bad),
                    "local-dev-user",
                    owner_req,
                    None,
                )
            assert exc_422_bad.value.status_code == 422
            assert exc_422_bad.value.detail["code"] == "invalid_budget_value"


@pytest.mark.asyncio
async def test_notional_daily_cap_team_defaults_by_member_tier_and_core_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Subscription notional daily cap defaults resolve per tier (external=200, internal=None in Everflow;
    both None in core), personal cap takes precedence, clearing default makes it unlimited, and admin is unaffected."""
    from src.dalton import access_tiers, settings as dalton_settings
    from src.dalton.budget.team_defaults import NOTIONAL_CAP_UNSET

    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    dalton_settings.get_dalton_config.cache_clear()

    rows: dict[str, dict[str, Any]] = {}
    notional_defaults: dict[str, Any] = {
        "internal": NOTIONAL_CAP_UNSET,
        "external": NOTIONAL_CAP_UNSET,
    }
    _fake_db(monkeypatch, rows, [Decimal("100")], notional_defaults=notional_defaults)

    tiers = {
        "u-ext": "external",
        "u-ext-personal": "external",
        "u-int": "internal",
        "u-admin": "admin",
        "u-admin-personal": "admin",
    }

    async def _get_tier(uid: str | None, *, conn: Any = None) -> str:
        _ = conn
        return tiers.get(str(uid or ""), "external")

    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, side_effect=_get_tier),
    )

    try:
        # 1. Everflow initial defaults: external -> 200 (team_default), internal -> None (unlimited)
        ext_cfg = await budget_service.resolve_user_budget_config(object(), "u-ext")
        assert ext_cfg["notional_daily_cap_usd"] == Decimal("200")
        assert ext_cfg["personal_notional_daily_cap_usd"] is None
        assert ext_cfg["team_default_notional_daily_cap_usd"] == Decimal("200")
        assert ext_cfg["notional_daily_cap_source"] == "team_default"
        assert budget_service.is_notional_daily_cap_exhausted(
            {
                "notional_cap_usd": float(ext_cfg["notional_daily_cap_usd"]),
                "subscription_notional_usd": 200.0,
            }
        )

        int_cfg = await budget_service.resolve_user_budget_config(object(), "u-int")
        assert int_cfg["notional_daily_cap_usd"] is None
        assert int_cfg["notional_daily_cap_source"] is None

        # 2. Personal value takes precedence over team default
        rows["u-ext-personal"] = {"user_id": "u-ext-personal", "notional_daily_cap_usd": Decimal("50")}
        ext_personal_cfg = await budget_service.resolve_user_budget_config(
            object(), "u-ext-personal", include_team_default=True
        )
        assert ext_personal_cfg["notional_daily_cap_usd"] == Decimal("50")
        assert ext_personal_cfg["personal_notional_daily_cap_usd"] == Decimal("50")
        assert ext_personal_cfg["team_default_notional_daily_cap_usd"] == Decimal("200")
        assert ext_personal_cfg["notional_daily_cap_source"] == "personal"

        # 3. Admin is unaffected by internal/external defaults; personal cap still applies if explicitly set
        admin_saved = await budget_service.save_budget_settings(
            "u-admin",
            internal_notional_daily_cap_usd=150.0,
            include_company=True,
        )
        assert admin_saved["internal_notional_daily_cap_usd"] == 150.0
        assert admin_saved["external_notional_daily_cap_usd"] == 200.0
        assert admin_saved["team_default_notional_daily_cap_usd"] is None
        assert admin_saved["notional_daily_cap_source"] is None

        admin_cfg = await budget_service.resolve_user_budget_config(object(), "u-admin")
        assert admin_cfg["notional_daily_cap_usd"] is None
        assert admin_cfg["notional_daily_cap_source"] is None

        rows["u-admin-personal"] = {"user_id": "u-admin-personal", "notional_daily_cap_usd": Decimal("300")}
        admin_personal_cfg = await budget_service.resolve_user_budget_config(object(), "u-admin-personal")
        assert admin_personal_cfg["notional_daily_cap_usd"] == Decimal("300")
        assert admin_personal_cfg["notional_daily_cap_source"] == "personal"

        # Internal member picks up the saved internal default (150)
        int_after_set = await budget_service.resolve_user_budget_config(object(), "u-int")
        assert int_after_set["notional_daily_cap_usd"] == Decimal("150")
        assert int_after_set["notional_daily_cap_source"] == "team_default"

        # Non-admin GET /budget exposes effective source & tier default without leaking admin team fields
        ext_settings = await budget_service.get_budget_settings("u-ext", include_company=False)
        assert ext_settings["notional_daily_cap_usd"] is None
        assert ext_settings["team_default_notional_daily_cap_usd"] == 200.0
        assert ext_settings["notional_daily_cap_source"] == "team_default"
        assert "internal_notional_daily_cap_usd" not in ext_settings
        assert "external_notional_daily_cap_usd" not in ext_settings

        # 4. Clearing external/internal default to None makes them unlimited (overrides dalton.yaml 200)
        cleared = await budget_service.save_budget_settings(
            "u-admin",
            internal_notional_daily_cap_usd=None,
            external_notional_daily_cap_usd=None,
            include_company=True,
        )
        assert cleared["internal_notional_daily_cap_usd"] is None
        assert cleared["external_notional_daily_cap_usd"] is None

        ext_unlimited = await budget_service.resolve_user_budget_config(object(), "u-ext")
        assert ext_unlimited["notional_daily_cap_usd"] is None
        assert ext_unlimited["notional_daily_cap_source"] is None
        assert not budget_service.is_notional_daily_cap_exhausted(
            {"notional_cap_usd": None, "subscription_notional_usd": 500.0}
        )

        int_unlimited = await budget_service.resolve_user_budget_config(object(), "u-int")
        assert int_unlimited["notional_daily_cap_usd"] is None
        assert int_unlimited["notional_daily_cap_source"] is None

        # 5. Core profile (dalton.core.yaml): external YAML default is empty, internal has no YAML key
        notional_defaults["internal"] = NOTIONAL_CAP_UNSET
        notional_defaults["external"] = NOTIONAL_CAP_UNSET
        monkeypatch.setenv("DALTON_PROFILE", "core")
        dalton_settings.get_dalton_config.cache_clear()
        core_budget = dalton_settings.get_dalton_settings().budget
        assert not hasattr(core_budget, "default_internal_notional_daily_cap_usd")
        assert core_budget.default_external_notional_daily_cap_usd is None

        ext_core = await budget_service.resolve_user_budget_config(object(), "u-ext")
        int_core = await budget_service.resolve_user_budget_config(object(), "u-int")
        assert ext_core["notional_daily_cap_usd"] is None
        assert int_core["notional_daily_cap_usd"] is None
    finally:
        dalton_settings.get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_team_budget_save_is_atomic_on_validation_and_mid_tx_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Team budget save validates all fields before writing and commits all writes in one transaction.

    Repro: clearing external notional cap + company unattended cash cap = 1_000_000 (overflow)
    must fail with 422 without modifying external notional cap; a DB failure on the later write
    inside the transaction must roll back earlier writes in the same transaction.
    """
    from src.dalton.budget.team_defaults import NOTIONAL_CAP_UNSET

    rows: dict[str, dict[str, Any]] = {}
    team_cap: list[Decimal | None] = [Decimal("100")]
    notional_defaults: dict[str, Any] = {
        "internal": NOTIONAL_CAP_UNSET,
        "external": Decimal("200"),
    }
    tx_log = _fake_db(monkeypatch, rows, team_cap, notional_defaults=notional_defaults)

    # 1. Repro: external_notional_daily_cap_usd=None + company_unattended_cash_daily_cap_usd=1_000_000
    #    must fail up-front validation with 422 and never touch any stored field.
    with ExitStack() as stack:
        _patches(stack, catalog_admin=True)
        stack.enter_context(
            patch.object(dalton_router, "save_budget_settings", budget_service.save_budget_settings)
        )
        with pytest.raises(HTTPException) as exc_overflow:
            await update_budget_endpoint(
                BudgetSettingsUpdateRequest.model_validate(
                    {
                        "external_notional_daily_cap_usd": None,
                        "company_unattended_cash_daily_cap_usd": 1_000_000,
                    }
                ),
                "u-admin",
                _request(),
                _bearer(),
            )
    assert exc_overflow.value.status_code == 422
    assert exc_overflow.value.detail["code"] == "budget_cap_too_large"
    assert notional_defaults["external"] == Decimal("200")
    assert tx_log["tx_entries"] == 0
    assert tx_log["write_conns"] == []

    # 2. All valid multi-field team save runs inside a single transaction on the same conn.
    await budget_service.save_budget_settings(
        "u-admin",
        new_member_daily_cap_usd=80.0,
        internal_notional_daily_cap_usd=120.0,
        external_notional_daily_cap_usd=None,
        company_unattended_cash_daily_cap_usd=15.0,
        include_company=True,
    )
    assert tx_log["tx_entries"] == 1
    assert tx_log["rollbacks"] == 0
    used_conns = {entry[-1] for entry in tx_log["write_conns"]}
    assert len(used_conns) == 1 and None not in used_conns
    assert team_cap[0] == Decimal("80")
    assert notional_defaults["internal"] == Decimal("120")
    assert notional_defaults["external"] is None

    # 3. A DB error on the company cash cap write mid-transaction rolls back the earlier notional write.
    notional_defaults["external"] = Decimal("200")
    tx_log["write_conns"].clear()

    async def _failing_upsert(
        user_id: Any,
        daily_cap_usd: Any,
        default_task_cap_usd: Any,
        unattended_cash_daily_cap_usd: Any = budget_service._UNSET,
        notional_daily_cap_usd: Any = budget_service._UNSET,
        *,
        conn: Any = None,
    ) -> dict[str, Any]:
        _ = (user_id, daily_cap_usd, default_task_cap_usd, unattended_cash_daily_cap_usd, notional_daily_cap_usd, conn)
        raise RuntimeError("simulated DB failure")

    budget_service.upsert_budget_config.side_effect = _failing_upsert
    with pytest.raises(RuntimeError, match="simulated DB failure"):
        await budget_service.save_budget_settings(
            "u-admin",
            external_notional_daily_cap_usd=None,
            company_unattended_cash_daily_cap_usd=25.0,
            include_company=True,
        )
    assert tx_log["rollbacks"] == 1
    assert notional_defaults["external"] == Decimal("200")


def test_yaml_budget_defaults_use_shared_normalize_daily_cap_usd() -> None:
    """YAML budget defaults reuse normalize_daily_cap_usd so invalid/overflow/underflow values are rejected."""
    from pydantic import ValidationError

    from src.dalton.settings import DaltonBudgetDefaults

    valid = DaltonBudgetDefaults(
        default_daily_cap_usd=100,
        default_external_notional_daily_cap_usd=200,
        unattended_cash_daily_cap_usd=2.0,
        company_unattended_cash_daily_cap_usd=10.0,
    )
    assert valid.default_daily_cap_usd == 100.0
    assert valid.default_external_notional_daily_cap_usd == 200.0
    assert valid.unattended_cash_daily_cap_usd == 2.0
    assert valid.company_unattended_cash_daily_cap_usd == 10.0

    for bad in (-1, 1_000_000, 0.0000004, True):
        with pytest.raises(ValidationError):
            DaltonBudgetDefaults(default_external_notional_daily_cap_usd=bad)
        with pytest.raises(ValidationError):
            DaltonBudgetDefaults(default_daily_cap_usd=bad)
        with pytest.raises(ValidationError):
            DaltonBudgetDefaults(unattended_cash_daily_cap_usd=bad)
        with pytest.raises(ValidationError):
            DaltonBudgetDefaults(company_unattended_cash_daily_cap_usd=bad)

    for field in ("unattended_cash_daily_cap_usd", "company_unattended_cash_daily_cap_usd"):
        with pytest.raises(ValidationError):
            DaltonBudgetDefaults(**{field: None})


@pytest.mark.asyncio
async def test_team_notional_defaults_router_validation_and_save() -> None:
    """Admin web session saves and clears team notional defaults; invalid values return 422."""
    with ExitStack() as stack:
        save = _patches(stack, catalog_admin=True)
        out = await update_budget_endpoint(
            BudgetSettingsUpdateRequest.model_validate(
                {"internal_notional_daily_cap_usd": 120.0, "external_notional_daily_cap_usd": None}
            ),
            "u-1",
            _request(),
            _bearer(),
        )
    assert out == {"ok": True}
    assert save.call_args.kwargs["internal_notional_daily_cap_usd"] == 120.0
    assert save.call_args.kwargs["external_notional_daily_cap_usd"] is None

    with ExitStack() as stack:
        _patches(stack, catalog_admin=True)
        stack.enter_context(
            patch.object(dalton_router, "save_budget_settings", budget_service.save_budget_settings)
        )
        with pytest.raises(HTTPException) as exc_neg:
            await update_budget_endpoint(
                BudgetSettingsUpdateRequest(external_notional_daily_cap_usd=-5),
                "u-1",
                _request(),
                _bearer(),
            )
        assert exc_neg.value.status_code == 422
        assert exc_neg.value.detail["code"] == "invalid_budget_value"
