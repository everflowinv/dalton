"""A stored level grants only what its agreement still covers."""

from __future__ import annotations

import pytest

from src.server.services.trading_permission import (
    DEFAULT_TRADING_PERMISSION,
    TRADING_AGREEMENT_VERSION,
    agreement_stamp,
    TradingPermission,
    effective_permission,
)


@pytest.mark.parametrize("level", ["plan_first", "autonomous"])
def test_a_level_that_skips_approval_holds_only_under_the_current_agreement(level):
    assert effective_permission(level, TRADING_AGREEMENT_VERSION) is TradingPermission(level)
    assert effective_permission(level, TRADING_AGREEMENT_VERSION - 1) is DEFAULT_TRADING_PERMISSION
    assert effective_permission(level, None) is DEFAULT_TRADING_PERMISSION


@pytest.mark.parametrize("level", ["no_trading", "approve_each"])
def test_a_level_that_asks_needs_no_agreement(level):
    assert effective_permission(level, None) is TradingPermission(level)


@pytest.mark.parametrize("stored", [None, "", "yolo", 3, {}])
def test_anything_unreadable_asks(stored):
    assert effective_permission(stored, TRADING_AGREEMENT_VERSION) is DEFAULT_TRADING_PERMISSION
    assert DEFAULT_TRADING_PERMISSION.asks


# DALTON-HOOK(hide-trading): trading-permission API always returns no_trading on GET and 403 on PUT
@pytest.mark.asyncio
async def test_trading_permission_endpoints_enforce_no_trading_and_forbid_writes():
    from httpx import ASGITransport, AsyncClient

    from src.server.app.trading_permission import router
    from tests.conftest import create_test_app

    app = create_test_app(router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        get_resp = await client.get("/api/v1/users/me/trading-permission")
        assert get_resp.status_code == 200
        body = get_resp.json()
        assert body["level"] == "no_trading"
        assert body["paper_level"] == "no_trading"
        assert body["rationale_rule"] == "off"
        assert body["paper_rationale_rule"] == "off"

        for level in ("no_trading", "approve_each", "plan_first", "autonomous"):
            put_resp = await client.put(
                "/api/v1/users/me/trading-permission",
                json={"level": level, "agreement_version": TRADING_AGREEMENT_VERSION},
            )
            assert put_resp.status_code == 403
            assert "disabled in Dalton" in put_resp.json()["detail"]


@pytest.mark.parametrize("level", list(TradingPermission))
def test_a_choice_reads_back_as_made(level):
    assert effective_permission(level.value, agreement_stamp(level)) is level


def test_a_server_from_before_plans_asks_about_every_order_of_a_user_who_chose_them():
    """It lets every order out at ``plan_first``, once the acceptance beside it
    is the version it knows."""
    assert agreement_stamp(TradingPermission.PLAN_FIRST) != TRADING_AGREEMENT_VERSION
    assert agreement_stamp(TradingPermission.AUTONOMOUS) == TRADING_AGREEMENT_VERSION
