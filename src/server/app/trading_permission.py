"""The user's trading permission: read it, and change it.

Its own endpoint rather than a preference key: preferences are written by the
agent too (its profile files and its preference tool), and a level that lets
orders skip approval must only ever come from the user accepting the agreement.
"""

import logging
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, model_validator

# DALTON-HOOK(hide-trading): database trading_permission helpers unused since endpoint is locked to NO_TRADING
from src.server.services.trading_permission import (
    TRADING_AGREEMENT_VERSION,
    RationaleRule,
    TradingPermission,
)
from src.server.utils.api import CurrentUserId, handle_api_exceptions

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["Users"])


class TradingPermissionResponse(BaseModel):
    #: The level for real money, instructions staged at a brokerage included.
    level: TradingPermission
    #: The level for orders in a brokerage's simulated account.
    paper_level: TradingPermission
    #: Whether a real-money order says what it rests on, and a paper one.
    rationale_rule: RationaleRule
    paper_rationale_rule: RationaleRule
    #: The agreement a client must send back to choose a level that needs one.
    agreement_version: int = TRADING_AGREEMENT_VERSION
    agreed_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class TradingPermissionUpdate(BaseModel):
    #: Any of the four; one left out stays as it is.
    level: Optional[TradingPermission] = None
    paper_level: Optional[TradingPermission] = None
    rationale_rule: Optional[RationaleRule] = None
    paper_rationale_rule: Optional[RationaleRule] = None
    #: Required, and must be the current version, for a live level that lets
    #: an order out with no approval of its own; ignored for one that asks.
    agreement_version: Optional[int] = None

    @model_validator(mode="after")
    def _names_a_change(self) -> "TradingPermissionUpdate":
        if not (self.level or self.paper_level or self.rationale_rule or self.paper_rationale_rule):
            raise ValueError("name a level, a paper_level, a rationale_rule or a paper_rationale_rule")
        return self


@router.get(
    "/users/me/trading-permission", response_model=TradingPermissionResponse
)
@handle_api_exceptions("get trading permission", logger)
async def get_trading_permission(user_id: CurrentUserId):
    # DALTON-HOOK(hide-trading): always return strictest permission level (no_trading)
    return TradingPermissionResponse(
        level=TradingPermission.NO_TRADING,
        paper_level=TradingPermission.NO_TRADING,
        rationale_rule=RationaleRule.OFF,
        paper_rationale_rule=RationaleRule.OFF,
    )


@router.put(
    "/users/me/trading-permission", response_model=TradingPermissionResponse
)
@handle_api_exceptions("update trading permission", logger)
async def update_trading_permission(
    body: TradingPermissionUpdate, user_id: CurrentUserId
):
    # DALTON-HOOK(hide-trading): forbid changing trading permission in Dalton
    raise HTTPException(
        status_code=403,
        detail="Trading permissions are disabled in Dalton (Dalton 已禁用交易权限设置)",
    )
