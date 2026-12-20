"""Backend tool registrations and FastAPI routers provided by `plugins/dalton_data/`."""

from __future__ import annotations

from typing import TYPE_CHECKING

from plugins.dalton_data.backend.app.market_digest_mail_router import (
    router as _market_digest_mail_router,
)
from src.dalton.capabilities import CapabilityId
from src.dalton.tools import DaltonToolRegistration, ToolMinTier

if TYPE_CHECKING:
    from fastapi import APIRouter

_ALL_ROLES: frozenset[str] = frozenset({"analyst", "chief_of_staff"})
_MIN_TIER: ToolMinTier = "non_external"

TOOL_REGISTRATIONS: tuple[DaltonToolRegistration, ...] = (
    DaltonToolRegistration(
        id="market_digest_tools",
        module="plugins.dalton_data.backend.tools.market_digest_tools",
        builder_name="create_market_digest_tools",
        tool_names=("market_digest_inputs",),
        roles=_ALL_ROLES,
        min_tier=_MIN_TIER,
        capability=CapabilityId.FUND_AUTOMATIONS,
        automation_only=True,
        profile_scope="finance",
    ),
    DaltonToolRegistration(
        id="market_digest_output_tools",
        module="plugins.dalton_data.backend.tools.market_digest_output_tools",
        builder_name="create_market_digest_output_tools",
        tool_names=("market_digest_output",),
        roles=_ALL_ROLES,
        min_tier=_MIN_TIER,
        capability=CapabilityId.FUND_AUTOMATIONS,
        automation_only=True,
        profile_scope="finance",
    ),
    DaltonToolRegistration(
        id="ai_finance_inputs_tools",
        module="plugins.dalton_data.backend.tools.ai_finance_inputs_tools",
        builder_name="create_ai_finance_inputs_tools",
        tool_names=("ai_finance_prepare", "ai_finance_read"),
        roles=_ALL_ROLES,
        min_tier=_MIN_TIER,
        capability=CapabilityId.FUND_AUTOMATIONS,
        automation_only=True,
        profile_scope="finance",
    ),
    DaltonToolRegistration(
        id="ai_finance_signals_tools",
        module="plugins.dalton_data.backend.tools.ai_finance_signals_tools",
        builder_name="create_ai_finance_signals_tools",
        tool_names=("ai_finance_signals",),
        roles=_ALL_ROLES,
        min_tier=_MIN_TIER,
        capability=CapabilityId.FUND_AUTOMATIONS,
        automation_only=True,
        profile_scope="finance",
    ),
    DaltonToolRegistration(
        id="ai_finance_report_tools",
        module="plugins.dalton_data.backend.tools.ai_finance_report_tools",
        builder_name="create_ai_finance_report_tools",
        tool_names=("ai_finance_report",),
        roles=_ALL_ROLES,
        min_tier=_MIN_TIER,
        capability=CapabilityId.FUND_AUTOMATIONS,
        automation_only=True,
        profile_scope="finance",
    ),
    DaltonToolRegistration(
        id="podcast_weekly_tools",
        module="plugins.dalton_data.backend.tools.podcast_weekly_tools",
        builder_name="create_podcast_weekly_tools",
        tool_names=("podcast_weekly_read", "podcast_weekly_write"),
        roles=_ALL_ROLES,
        min_tier=_MIN_TIER,
        capability=CapabilityId.FUND_AUTOMATIONS,
        kwarg_mode="filesystem",
        profile_scope="finance",
    ),
)

ROUTERS: tuple[APIRouter, ...] = (_market_digest_mail_router,)
