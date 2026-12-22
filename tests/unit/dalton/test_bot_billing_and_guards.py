"""Tests for user background LLM billing/budget gating and bot-creation boundaries.

Covers:
1. ``thread_title.py``, ``bots/notes.py``, and ``bots/suggest.py`` routing through
   ``complete_user_background`` -> ``dalton_complete`` when Dalton's local budget
   gate is active:
   - Single upstream ``resolve_llm_config`` pass (no explicit ``request_model``),
     preserving background low reasoning effort (``background_default_effort``),
     user attribution, and journal ``model_key`` matching the model actually sent.
   - Off-plan saved background model and Claude Code saved background model
     falling back to the deployment default instead of raising.
   - Budget exhaustion skipping the provider send and keeping each caller's
     existing fallback (raw-query title + placeholder handle, owed notes, empty
     suggestions).
2. Local budget gate disabled: all three callers invoke ``llm_service.complete``
   directly without budget or journal calls.
3. Colleague turns cannot create bots: a real ``lac1.`` computer CLI token is
   rejected with 401 by the real session auth path (both ``supabase`` and
   ``local`` modes), and targeting a colleague's workspace returns 404
   ``workspace_not_found``.
"""

from __future__ import annotations

import asyncio
import secrets
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import create_autospec

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from langchain_core.language_models.chat_models import BaseChatModel

from harness.config.agent import AgentConfig, CredentialSource, LLMConfig
from harness.config.core import (
    DaytonaConfig,
    FilesystemConfig,
    LoggingConfig,
    MCPConfig,
    SandboxConfig,
    SecurityConfig,
)
from src.dalton import auth as dalton_auth
from src.dalton.budget import gate as budget_gate
from src.dalton.llm import complete as complete_mod
from src.server import runtime as server_runtime
from src.server.app import bots as bots_app
from src.server.auth import computer_token_core
from src.server.database import bots as bots_db
from src.server.services import cli_tokens, membership, platform_client, thread_handles, thread_title
from src.server.services.bots import notes as bot_notes
from src.server.services.bots import service as bots_service
from src.server.services.bots import suggest as bot_suggest
from src.server.services.llm import clients as llm_clients
from src.server.services.llm import config as llm_config_mod
from src.server.services.llm import service as llm_service_mod
from src.server.services.llm import user_models
from src.server.services.llm.service import LLMService
from src.utils.cache.redis_cache import RedisCacheClient
from src.server.services.policy import ALLOW_ALL
from src.server.utils import api as server_api

USER_ID = "user-owner-1"
COLLEAGUE_ID = "user-colleague-2"
BOT_ID = "22222222-2222-4222-8222-222222222222"
THREAD_ID = "44444444-4444-4444-8444-444444444444"
WS_ID = "55555555-5555-4555-8555-555555555555"
COMPUTER_ID = "66666666-6666-4666-8666-666666666666"

DEPLOY_BG_MODEL = "gpt-6.1-terra"
SAVED_BG_MODEL = "claude-haiku-5-5"
OFF_PLAN_BG_MODEL = "claude-sonnet-5-5"
CLAUDE_CODE_BG_MODEL = "claude-haiku-5-5-code"


def _make_agent_config(
    *,
    primary: str = "gpt-6.2-sol",
    background: str = DEPLOY_BG_MODEL,
) -> AgentConfig:
    return AgentConfig(
        llm=LLMConfig(name=primary, background=background),
        security=SecurityConfig(),
        logging=LoggingConfig(),
        sandbox=SandboxConfig(daytona=DaytonaConfig(api_key="test-key")),
        mcp=MCPConfig(),
        filesystem=FilesystemConfig(),
    )


@pytest.fixture(autouse=True)
def _notes_call_lock(monkeypatch: pytest.MonkeyPatch):
    """The notes call holds a Redis lock, which a unit test has none of."""
    cache = create_autospec(RedisCacheClient, instance=True)
    cache.acquire_lock.return_value = True
    monkeypatch.setattr(bot_notes, "get_cache_client", lambda: cache)


def _patch_real_llm_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    *,
    admitted: bool = True,
    saved_pref: dict | None = None,
    plan_tiers: dict[str, int] | None = None,
    user_plan_tier: int = 1,
    api_result=None,
    api_side_effect=None,
    client_metadata_override: dict | None = None,
):
    """Wire a real ``LLMService`` + real ``resolve_llm_config`` with ``create_autospec`` I/O stubs."""
    inspect_fn = create_autospec(
        complete_mod.inspect_journal_state,
        return_value=("proceed", None),
    )
    claim_fn = create_autospec(
        complete_mod.claim_journal_invocation,
        return_value=("claimed", {"attempt": 1}),
    )
    done_fn = create_autospec(
        complete_mod.complete_journal_done,
        return_value=None,
    )
    fail_fn = create_autospec(
        complete_mod.complete_journal_failed,
        return_value=None,
    )
    budget_fn = create_autospec(
        complete_mod._check_cash_budget_admission,
        return_value=(
            (True, None, None, None)
            if admitted
            else (False, "budget_exhausted", "今日现金额度已用完", None)
        ),
    )
    provider_event_fn = create_autospec(
        complete_mod.record_provider_event,
        return_value=None,
    )
    real_resolve_pricing = complete_mod._resolve_model_pricing_identity
    resolve_pricing_fn = create_autospec(
        real_resolve_pricing,
        side_effect=real_resolve_pricing,
    )
    monkeypatch.setattr(complete_mod, "inspect_journal_state", inspect_fn)
    monkeypatch.setattr(complete_mod, "claim_journal_invocation", claim_fn)
    monkeypatch.setattr(complete_mod, "complete_journal_done", done_fn)
    monkeypatch.setattr(complete_mod, "complete_journal_failed", fail_fn)
    monkeypatch.setattr(complete_mod, "_check_cash_budget_admission", budget_fn)
    monkeypatch.setattr(complete_mod, "record_provider_event", provider_event_fn)
    monkeypatch.setattr(complete_mod, "_resolve_model_pricing_identity", resolve_pricing_fn)

    # Real resolve_llm_config boundary stubs (all create_autospec).
    pref_dict = dict(saved_pref or {})
    pref_fn = create_autospec(user_models.get_model_preference, return_value=pref_dict)
    monkeypatch.setattr(user_models, "get_model_preference", pref_fn)
    monkeypatch.setattr(
        llm_config_mod,
        "require_policy",
        create_autospec(llm_config_mod.require_policy, return_value=ALLOW_ALL),
    )
    monkeypatch.setattr(
        llm_config_mod,
        "load_user_context",
        create_autospec(llm_config_mod.load_user_context, return_value=None),
    )
    monkeypatch.setattr(
        llm_config_mod,
        "check_model_available",
        create_autospec(llm_config_mod.check_model_available, return_value=False),
    )
    monkeypatch.setattr(
        llm_config_mod,
        "gate_capabilities",
        create_autospec(llm_config_mod.gate_capabilities, return_value=None),
    )

    # Optional plan gating for off-plan fallback tests.
    if plan_tiers is not None:
        monkeypatch.setattr(
            platform_client,
            "platform_gating_active",
            create_autospec(platform_client.platform_gating_active, return_value=True),
        )
        monkeypatch.setattr(
            membership,
            "access_tier",
            create_autospec(membership.access_tier, return_value=user_plan_tier),
        )

        async def _classify(user_id, model, **kwargs):
            return user_models.ModelSource.SYSTEM, {
                "provider": "anthropic" if "claude" in model else "openai",
                "tier": plan_tiers.get(model, 0),
            }

        monkeypatch.setattr(
            user_models,
            "classify_model",
            create_autospec(user_models.classify_model, side_effect=_classify),
        )
        monkeypatch.setattr(
            llm_clients,
            "walk_byok_candidates",
            create_autospec(llm_clients.walk_byok_candidates, return_value=(None, None)),
        )
        monkeypatch.setattr(
            llm_clients,
            "_resolve_custom_model_byok",
            create_autospec(
                llm_clients._resolve_custom_model_byok,
                return_value=(None, None, {}),
            ),
        )
    else:
        monkeypatch.setattr(
            user_models,
            "classify_model",
            create_autospec(
                user_models.classify_model,
                return_value=(user_models.ModelSource.SYSTEM, None),
            ),
        )

    # Spy on resolve_llm_config while still executing the real implementation!
    real_resolve_llm_config = llm_config_mod.resolve_llm_config
    resolve_calls: list[dict] = []

    async def _spy_resolve_llm_config(*args, **kwargs):
        resolve_calls.append({"args": args, "kwargs": dict(kwargs)})
        return await real_resolve_llm_config(*args, **kwargs)

    monkeypatch.setattr(
        llm_service_mod,
        "resolve_llm_config",
        create_autospec(real_resolve_llm_config, side_effect=_spy_resolve_llm_config),
    )

    # Record the exact (effective_model, reasoning_effort) that real resolve_llm_config
    # passes to resolve_clients, and bind a stub chat client carrying its resolved name.
    resolved_clients: list[dict] = []

    async def _fake_resolve_clients(
        config,
        user_id,
        effective_model,
        model_pref,
        roles,
        *,
        reasoning_effort=None,
        **_kwargs,
    ):
        client = create_autospec(BaseChatModel, instance=True)
        client.metadata = (
            dict(client_metadata_override)
            if client_metadata_override is not None
            else {
                "pricing_model_id": effective_model,
                "pricing_provider": "anthropic" if "claude" in effective_model else "openai",
                "billing_type": "platform",
            }
        )
        config.llm_client = client
        config.credential_source = CredentialSource.PLATFORM
        resolved_clients.append(
            {
                "user_id": user_id,
                "effective_model": effective_model,
                "reasoning_effort": reasoning_effort,
                "client": client,
            }
        )

    resolve_clients_fn = create_autospec(
        llm_config_mod.resolve_clients,
        side_effect=_fake_resolve_clients,
    )
    monkeypatch.setattr(llm_config_mod, "resolve_clients", resolve_clients_fn)

    # Stub make_api_call on llm_service_mod so we verify no send happens on budget reject.
    if api_side_effect is not None:
        make_api_call_fn = create_autospec(
            llm_service_mod.make_api_call,
            side_effect=api_side_effect,
        )
    else:
        make_api_call_fn = create_autospec(
            llm_service_mod.make_api_call,
            return_value=api_result,
        )
    monkeypatch.setattr(llm_service_mod, "make_api_call", make_api_call_fn)

    svc = LLMService(agent_config=_make_agent_config())
    monkeypatch.setattr(server_runtime, "llm_service", svc, raising=False)

    return {
        "llm_service": svc,
        "inspect": inspect_fn,
        "claim": claim_fn,
        "done": done_fn,
        "fail": fail_fn,
        "budget": budget_fn,
        "pref": pref_fn,
        "resolve_calls": resolve_calls,
        "resolved_clients": resolved_clients,
        "make_api_call": make_api_call_fn,
        "resolve_pricing": resolve_pricing_fn,
    }


# ---------------------------------------------------------------------------
# 1. Gate ON: all three background callers bill the right user with real
#    upstream model + low reasoning effort resolution (single pass, no request_model)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_thread_title_bills_user_with_resolved_model_and_low_effort_when_gate_enabled(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        budget_gate,
        "local_gate_enabled",
        create_autospec(budget_gate.local_gate_enabled, return_value=True),
    )
    hooks = _patch_real_llm_pipeline(
        monkeypatch,
        admitted=True,
        saved_pref={"preferred_background_model": SAVED_BG_MODEL},
        api_result=(
            thread_title.ThreadTitleSchema(title="NVDA Q4 Margin Breakdown"),
            {"input_tokens": 160, "output_tokens": 24, "total_tokens": 184},
        ),
    )
    monkeypatch.setattr(
        thread_title,
        "handles_on",
        create_autospec(thread_title.handles_on, return_value=False),
    )
    cas_fn = create_autospec(
        thread_title.update_thread_title_cas,
        return_value={"workspace_id": WS_ID, "updated_at": datetime.now(timezone.utc)},
    )
    publish_fn = create_autospec(thread_title._publish, return_value=None)
    monkeypatch.setattr(thread_title, "update_thread_title_cas", cas_fn)
    monkeypatch.setattr(thread_title, "_publish", publish_fn)

    title, generated = await thread_title.generate_thread_title(
        thread_id=THREAD_ID,
        user_id=USER_ID,
        first_query="Break down NVDA Q4 gross margins",
        expected_title="Break down NVDA Q4 gross margins",
        llm_service=hooks["llm_service"],
    )

    assert (title, generated) == ("NVDA Q4 Margin Breakdown", True)
    assert len(hooks["resolve_calls"]) == 1
    assert hooks["resolve_calls"][0]["kwargs"]["request_model"] is None
    assert hooks["resolve_calls"][0]["kwargs"]["slot"] == "background"
    assert hooks["resolve_calls"][0]["kwargs"]["reasoning_effort"] is None

    assert len(hooks["resolved_clients"]) == 1
    assert hooks["resolved_clients"][0]["effective_model"] == SAVED_BG_MODEL
    assert hooks["resolved_clients"][0]["reasoning_effort"] == "low"

    hooks["budget"].assert_awaited_once_with(USER_ID, thread_id=None, workspace_id=None)
    hooks["resolve_pricing"].assert_not_awaited()
    hooks["claim"].assert_awaited_once()
    claim_kw = hooks["claim"].await_args.kwargs
    assert claim_kw["user_id"] == USER_ID
    assert claim_kw["purpose"] == "thread_title"
    assert claim_kw["model_key"] == SAVED_BG_MODEL

    hooks["done"].assert_awaited_once()
    done_kw = hooks["done"].await_args.kwargs
    assert done_kw["response"] is None
    assert done_kw["usage"]["input_tokens"] == 160
    assert done_kw["usage"]["output_tokens"] == 24
    assert done_kw["cash_usd"] > Decimal("0")
    cas_fn.assert_awaited_once_with(
        THREAD_ID, "NVDA Q4 Margin Breakdown", "Break down NVDA Q4 gross margins"
    )


@pytest.mark.asyncio
async def test_partial_client_billing_metadata_falls_back_to_pricing_identity_lookup(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        budget_gate,
        "local_gate_enabled",
        create_autospec(budget_gate.local_gate_enabled, return_value=True),
    )
    hooks = _patch_real_llm_pipeline(
        monkeypatch,
        admitted=True,
        saved_pref={"preferred_background_model": SAVED_BG_MODEL},
        api_result=(
            thread_title.ThreadTitleSchema(title="Fallback Identity Title"),
            {"input_tokens": 100, "output_tokens": 15, "total_tokens": 115},
        ),
        client_metadata_override={"pricing_model_id": SAVED_BG_MODEL},
    )
    monkeypatch.setattr(
        thread_title,
        "handles_on",
        create_autospec(thread_title.handles_on, return_value=False),
    )
    monkeypatch.setattr(
        thread_title,
        "update_thread_title_cas",
        create_autospec(
            thread_title.update_thread_title_cas,
            return_value={"workspace_id": WS_ID, "updated_at": datetime.now(timezone.utc)},
        ),
    )
    monkeypatch.setattr(
        thread_title,
        "_publish",
        create_autospec(thread_title._publish, return_value=None),
    )

    title, generated = await thread_title.generate_thread_title(
        thread_id=THREAD_ID,
        user_id=USER_ID,
        first_query="Check fallback identity lookup",
        expected_title="Check fallback identity lookup",
        llm_service=hooks["llm_service"],
    )

    assert (title, generated) == ("Fallback Identity Title", True)
    hooks["resolve_pricing"].assert_awaited_once()
    assert hooks["claim"].await_args.kwargs["model_key"] == SAVED_BG_MODEL


@pytest.mark.asyncio
async def test_bot_notes_bills_user_with_resolved_model_and_low_effort_when_gate_enabled(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        budget_gate,
        "local_gate_enabled",
        create_autospec(budget_gate.local_gate_enabled, return_value=True),
    )
    hooks = _patch_real_llm_pipeline(
        monkeypatch,
        admitted=True,
        saved_pref={"preferred_background_model": SAVED_BG_MODEL},
        api_result=(
            bot_notes.BotNotesSchema(notes="Tracks US semis earnings. Prefers short bullet points."),
            {"input_tokens": 220, "output_tokens": 35, "total_tokens": 255},
        ),
    )
    notes_state_fn = create_autospec(
        bots_db.notes_state,
        return_value={"description": "", "mark": None, "messages": 3},
    )
    messages_fn = create_autospec(
        bots_db.persons_messages,
        return_value=["hi", "nvda margins", "keep it short"],
    )
    write_notes_fn = create_autospec(bots_db.write_notes, return_value=True)
    monkeypatch.setattr(bots_db, "notes_state", notes_state_fn)
    monkeypatch.setattr(bots_db, "persons_messages", messages_fn)
    monkeypatch.setattr(bots_db, "write_notes", write_notes_fn)

    await bot_notes.keep_notes_current(BOT_ID, USER_ID, THREAD_ID)

    assert len(hooks["resolve_calls"]) == 1
    assert hooks["resolve_calls"][0]["kwargs"]["request_model"] is None
    assert hooks["resolve_calls"][0]["kwargs"]["slot"] == "background"
    assert hooks["resolved_clients"][0]["effective_model"] == SAVED_BG_MODEL
    assert hooks["resolved_clients"][0]["reasoning_effort"] == "low"

    hooks["budget"].assert_awaited_once_with(USER_ID, thread_id=None, workspace_id=None)
    hooks["resolve_pricing"].assert_not_awaited()
    hooks["claim"].assert_awaited_once()
    claim_kw = hooks["claim"].await_args.kwargs
    assert claim_kw["user_id"] == USER_ID
    assert claim_kw["purpose"] == "bot_notes"
    assert claim_kw["model_key"] == SAVED_BG_MODEL

    hooks["done"].assert_awaited_once()
    done_kw = hooks["done"].await_args.kwargs
    assert done_kw["response"] is None
    assert done_kw["usage"]["input_tokens"] == 220
    assert done_kw["usage"]["output_tokens"] == 35
    assert done_kw["cash_usd"] > Decimal("0")

    write_notes_fn.assert_awaited_once_with(
        BOT_ID,
        USER_ID,
        THREAD_ID,
        was="",
        was_mark=None,
        mark=3,
        notes="Tracks US semis earnings. Prefers short bullet points.",
    )


@pytest.mark.asyncio
async def test_bot_suggest_bills_user_with_resolved_model_and_low_effort_when_gate_enabled(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        budget_gate,
        "local_gate_enabled",
        create_autospec(budget_gate.local_gate_enabled, return_value=True),
    )
    hooks = _patch_real_llm_pipeline(
        monkeypatch,
        admitted=True,
        saved_pref={"preferred_background_model": SAVED_BG_MODEL},
        api_result=(
            bot_suggest.BotNamesSchema(
                names=[
                    bot_suggest._SuggestedName(name="Scout", handle="scout"),
                    bot_suggest._SuggestedName(name="Ledger", handle="ledger"),
                ],
                workspace=1,
            ),
            {"input_tokens": 180, "output_tokens": 45, "total_tokens": 225},
        ),
    )
    monkeypatch.setattr(
        bots_db,
        "list_handles",
        create_autospec(bots_db.list_handles, return_value=set()),
    )
    monkeypatch.setattr(
        bot_suggest,
        "get_workspaces_for_user",
        create_autospec(
            bot_suggest.get_workspaces_for_user,
            return_value=([{"workspace_id": WS_ID, "name": "Semis"}], 1),
        ),
    )

    out = await bot_suggest.suggest_bot_names(USER_ID, "Track semiconductor earnings")

    assert [(s.name, s.handle) for s in out.suggestions] == [
        ("Scout", "scout"),
        ("Ledger", "ledger"),
    ]
    assert out.workspace_id == WS_ID

    assert len(hooks["resolve_calls"]) == 1
    assert hooks["resolve_calls"][0]["kwargs"]["request_model"] is None
    assert hooks["resolve_calls"][0]["kwargs"]["slot"] == "background"
    assert hooks["resolved_clients"][0]["effective_model"] == SAVED_BG_MODEL
    assert hooks["resolved_clients"][0]["reasoning_effort"] == "low"

    hooks["budget"].assert_awaited_once_with(USER_ID, thread_id=None, workspace_id=None)
    hooks["resolve_pricing"].assert_not_awaited()
    hooks["claim"].assert_awaited_once()
    claim_kw = hooks["claim"].await_args.kwargs
    assert claim_kw["user_id"] == USER_ID
    assert claim_kw["purpose"] == "bot_suggest"
    assert claim_kw["model_key"] == SAVED_BG_MODEL

    hooks["done"].assert_awaited_once()
    done_kw = hooks["done"].await_args.kwargs
    assert done_kw["response"] is None
    assert done_kw["usage"]["input_tokens"] == 180
    assert done_kw["usage"]["output_tokens"] == 45
    assert done_kw["cash_usd"] > Decimal("0")


# ---------------------------------------------------------------------------
# 2. Gate ON: off-plan saved background model and Claude Code saved background
#    model fall back to the deployment default instead of raising, and the
#    journal records the fallback model that actually ran
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["thread_title", "bot_notes", "bot_suggest"])
async def test_off_plan_saved_background_model_falls_back_to_default_and_bills_actual_model(
    monkeypatch: pytest.MonkeyPatch,
    caller: str,
):
    monkeypatch.setattr(
        budget_gate,
        "local_gate_enabled",
        create_autospec(budget_gate.local_gate_enabled, return_value=True),
    )
    if caller == "thread_title":
        api_result = (
            thread_title.ThreadTitleSchema(title="Semis Capex Tracker"),
            {"input_tokens": 110, "output_tokens": 18, "total_tokens": 128},
        )
    elif caller == "bot_notes":
        api_result = (
            bot_notes.BotNotesSchema(notes="Follows wafer fab capex."),
            {"input_tokens": 130, "output_tokens": 20, "total_tokens": 150},
        )
    else:
        api_result = (
            bot_suggest.BotNamesSchema(
                names=[bot_suggest._SuggestedName(name="Fab", handle="fab")],
                workspace=None,
            ),
            {"input_tokens": 120, "output_tokens": 22, "total_tokens": 142},
        )

    hooks = _patch_real_llm_pipeline(
        monkeypatch,
        admitted=True,
        saved_pref={"preferred_background_model": OFF_PLAN_BG_MODEL},
        plan_tiers={OFF_PLAN_BG_MODEL: 2, DEPLOY_BG_MODEL: 2},
        user_plan_tier=1,
        api_result=api_result,
    )

    if caller == "thread_title":
        monkeypatch.setattr(
            thread_title,
            "handles_on",
            create_autospec(thread_title.handles_on, return_value=False),
        )
        monkeypatch.setattr(
            thread_title,
            "update_thread_title_cas",
            create_autospec(
                thread_title.update_thread_title_cas,
                return_value={"workspace_id": WS_ID, "updated_at": datetime.now(timezone.utc)},
            ),
        )
        monkeypatch.setattr(
            thread_title,
            "_publish",
            create_autospec(thread_title._publish, return_value=None),
        )
        title, generated = await thread_title.generate_thread_title(
            thread_id=THREAD_ID,
            user_id=USER_ID,
            first_query="Track wafer fab capex",
            expected_title="Track wafer fab capex",
            llm_service=hooks["llm_service"],
        )
        assert (title, generated) == ("Semis Capex Tracker", True)
    elif caller == "bot_notes":
        monkeypatch.setattr(
            bots_db,
            "notes_state",
            create_autospec(
                bots_db.notes_state,
                return_value={"description": "", "mark": None, "messages": 3},
            ),
        )
        monkeypatch.setattr(
            bots_db,
            "persons_messages",
            create_autospec(bots_db.persons_messages, return_value=["a", "b", "c"]),
        )
        write_notes_fn = create_autospec(bots_db.write_notes, return_value=True)
        monkeypatch.setattr(bots_db, "write_notes", write_notes_fn)
        await bot_notes.keep_notes_current(BOT_ID, USER_ID, THREAD_ID)
        write_notes_fn.assert_awaited_once()
    else:
        monkeypatch.setattr(
            bots_db,
            "list_handles",
            create_autospec(bots_db.list_handles, return_value=set()),
        )
        monkeypatch.setattr(
            bot_suggest,
            "get_workspaces_for_user",
            create_autospec(bot_suggest.get_workspaces_for_user, return_value=([], 0)),
        )
        out = await bot_suggest.suggest_bot_names(USER_ID, "Track wafer fab capex")
        assert [(s.name, s.handle) for s in out.suggestions] == [("Fab", "fab")]

    assert len(hooks["resolve_calls"]) == 1
    assert hooks["resolve_calls"][0]["kwargs"]["request_model"] is None
    assert hooks["resolved_clients"][0]["effective_model"] == DEPLOY_BG_MODEL
    assert hooks["resolved_clients"][0]["reasoning_effort"] == "low"
    assert hooks["claim"].await_args.kwargs["model_key"] == DEPLOY_BG_MODEL
    assert hooks["claim"].await_args.kwargs["purpose"] == caller
    hooks["done"].assert_awaited_once()


@pytest.mark.asyncio
async def test_claude_code_saved_background_model_reads_as_unset_and_bills_default(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        budget_gate,
        "local_gate_enabled",
        create_autospec(budget_gate.local_gate_enabled, return_value=True),
    )
    hooks = _patch_real_llm_pipeline(
        monkeypatch,
        admitted=True,
        saved_pref={"preferred_background_model": CLAUDE_CODE_BG_MODEL},
        api_result=(
            thread_title.ThreadTitleSchema(title="TSMC Monthly Revenue"),
            {"input_tokens": 95, "output_tokens": 15, "total_tokens": 110},
        ),
    )
    monkeypatch.setattr(
        thread_title,
        "handles_on",
        create_autospec(thread_title.handles_on, return_value=False),
    )
    monkeypatch.setattr(
        thread_title,
        "update_thread_title_cas",
        create_autospec(
            thread_title.update_thread_title_cas,
            return_value={"workspace_id": WS_ID, "updated_at": datetime.now(timezone.utc)},
        ),
    )
    monkeypatch.setattr(
        thread_title,
        "_publish",
        create_autospec(thread_title._publish, return_value=None),
    )

    title, generated = await thread_title.generate_thread_title(
        thread_id=THREAD_ID,
        user_id=USER_ID,
        first_query="Check TSMC monthly revenue",
        expected_title="Check TSMC monthly revenue",
        llm_service=hooks["llm_service"],
    )

    assert (title, generated) == ("TSMC Monthly Revenue", True)
    assert hooks["resolved_clients"][0]["effective_model"] == DEPLOY_BG_MODEL
    assert hooks["resolved_clients"][0]["reasoning_effort"] == "low"
    assert hooks["claim"].await_args.kwargs["model_key"] == DEPLOY_BG_MODEL


# ---------------------------------------------------------------------------
# 3. Gate ON: budget exhausted & timeout fallbacks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_thread_title_budget_exhausted_falls_back_to_raw_title_and_placeholder_handle(
    monkeypatch: pytest.MonkeyPatch,
):
    born_at = datetime.now(timezone.utc)
    monkeypatch.setattr(
        budget_gate,
        "local_gate_enabled",
        create_autospec(budget_gate.local_gate_enabled, return_value=True),
    )
    hooks = _patch_real_llm_pipeline(
        monkeypatch,
        admitted=False,
        saved_pref={"preferred_background_model": SAVED_BG_MODEL},
    )
    monkeypatch.setattr(
        thread_title,
        "handles_on",
        create_autospec(thread_title.handles_on, return_value=True),
    )
    monkeypatch.setattr(
        thread_title,
        "_read_thread",
        create_autospec(
            thread_title._read_thread,
            return_value={
                "workspace_id": WS_ID,
                "title": "raw first query",
                "created_at": born_at,
                "updated_at": born_at,
            },
        ),
    )
    cas_fn = create_autospec(thread_title.update_thread_title_cas, return_value=None)
    write_words_fn = create_autospec(thread_handles.write_words, return_value="thread-a1b2")
    publish_fn = create_autospec(thread_title._publish, return_value=None)
    monkeypatch.setattr(thread_title, "update_thread_title_cas", cas_fn)
    monkeypatch.setattr(thread_handles, "write_words", write_words_fn)
    monkeypatch.setattr(thread_title, "_publish", publish_fn)

    title, generated = await thread_title.generate_thread_title(
        thread_id=THREAD_ID,
        user_id=USER_ID,
        first_query="raw first query",
        expected_title="raw first query",
        llm_service=hooks["llm_service"],
    )

    assert (title, generated) == ("raw first query", False)
    hooks["budget"].assert_awaited_once_with(USER_ID, thread_id=None, workspace_id=None)
    hooks["claim"].assert_not_awaited()
    hooks["make_api_call"].assert_not_awaited()
    cas_fn.assert_not_awaited()
    write_words_fn.assert_awaited_once_with(THREAD_ID, None, born=born_at)


@pytest.mark.asyncio
async def test_bot_notes_skips_send_and_leaves_notes_owed_when_budget_exhausted(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        budget_gate,
        "local_gate_enabled",
        create_autospec(budget_gate.local_gate_enabled, return_value=True),
    )
    hooks = _patch_real_llm_pipeline(
        monkeypatch,
        admitted=False,
        saved_pref={"preferred_background_model": SAVED_BG_MODEL},
    )
    write_notes_fn = create_autospec(bots_db.write_notes, return_value=True)
    monkeypatch.setattr(
        bots_db,
        "notes_state",
        create_autospec(
            bots_db.notes_state,
            return_value={"description": "", "mark": None, "messages": 3},
        ),
    )
    monkeypatch.setattr(
        bots_db,
        "persons_messages",
        create_autospec(bots_db.persons_messages, return_value=["a", "b", "c"]),
    )
    monkeypatch.setattr(bots_db, "write_notes", write_notes_fn)

    await bot_notes.keep_notes_current(BOT_ID, USER_ID, THREAD_ID)

    hooks["budget"].assert_awaited_once()
    hooks["claim"].assert_not_awaited()
    hooks["make_api_call"].assert_not_awaited()
    write_notes_fn.assert_not_awaited()


@pytest.mark.asyncio
async def test_bot_suggest_returns_empty_without_send_when_budget_exhausted(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        budget_gate,
        "local_gate_enabled",
        create_autospec(budget_gate.local_gate_enabled, return_value=True),
    )
    hooks = _patch_real_llm_pipeline(
        monkeypatch,
        admitted=False,
        saved_pref={"preferred_background_model": SAVED_BG_MODEL},
    )
    monkeypatch.setattr(
        bots_db,
        "list_handles",
        create_autospec(bots_db.list_handles, return_value=set()),
    )
    monkeypatch.setattr(
        bot_suggest,
        "get_workspaces_for_user",
        create_autospec(bot_suggest.get_workspaces_for_user, return_value=([], 0)),
    )

    out = await bot_suggest.suggest_bot_names(USER_ID, "Track semiconductor earnings")

    assert out.suggestions == []
    assert out.workspace_id is None
    hooks["budget"].assert_awaited_once()
    hooks["claim"].assert_not_awaited()
    hooks["make_api_call"].assert_not_awaited()


@pytest.mark.asyncio
async def test_bot_notes_timeout_when_budget_gate_enabled_records_failure(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        budget_gate,
        "local_gate_enabled",
        create_autospec(budget_gate.local_gate_enabled, return_value=True),
    )

    async def _slow_api_call(*_args, **_kwargs):
        await asyncio.sleep(1.0)

    hooks = _patch_real_llm_pipeline(
        monkeypatch,
        admitted=True,
        saved_pref={"preferred_background_model": SAVED_BG_MODEL},
        api_side_effect=_slow_api_call,
    )
    monkeypatch.setattr(bot_notes, "_LLM_TIMEOUT_S", 0.02)

    write_notes_fn = create_autospec(bots_db.write_notes, return_value=True)
    monkeypatch.setattr(
        bots_db,
        "notes_state",
        create_autospec(
            bots_db.notes_state,
            return_value={"description": "", "mark": None, "messages": 3},
        ),
    )
    monkeypatch.setattr(
        bots_db,
        "persons_messages",
        create_autospec(bots_db.persons_messages, return_value=["a", "b", "c"]),
    )
    monkeypatch.setattr(bots_db, "write_notes", write_notes_fn)

    await bot_notes.keep_notes_current(BOT_ID, USER_ID, THREAD_ID)

    hooks["fail"].assert_awaited_once()
    assert hooks["fail"].await_args.kwargs["error_kind"] == "timeout"
    write_notes_fn.assert_not_awaited()


# ---------------------------------------------------------------------------
# 4. Gate OFF: all three callers call llm_service.complete directly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_thread_title_uses_direct_complete_when_budget_gate_disabled(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        budget_gate,
        "local_gate_enabled",
        create_autospec(budget_gate.local_gate_enabled, return_value=False),
    )
    budget_fn = create_autospec(complete_mod._check_cash_budget_admission)
    claim_fn = create_autospec(complete_mod.claim_journal_invocation)
    monkeypatch.setattr(complete_mod, "_check_cash_budget_admission", budget_fn)
    monkeypatch.setattr(complete_mod, "claim_journal_invocation", claim_fn)

    llm_svc = create_autospec(LLMService, instance=True)
    llm_svc.complete.return_value = thread_title.ThreadTitleSchema(title="Direct Title")
    monkeypatch.setattr(
        thread_title,
        "handles_on",
        create_autospec(thread_title.handles_on, return_value=False),
    )
    cas_fn = create_autospec(
        thread_title.update_thread_title_cas,
        return_value={"workspace_id": WS_ID, "updated_at": datetime.now(timezone.utc)},
    )
    monkeypatch.setattr(thread_title, "update_thread_title_cas", cas_fn)
    monkeypatch.setattr(
        thread_title,
        "_publish",
        create_autospec(thread_title._publish, return_value=None),
    )

    title, generated = await thread_title.generate_thread_title(
        thread_id=THREAD_ID,
        user_id=USER_ID,
        first_query="Direct title query",
        expected_title="Direct title query",
        llm_service=llm_svc,
    )

    assert (title, generated) == ("Direct Title", True)
    budget_fn.assert_not_awaited()
    claim_fn.assert_not_awaited()
    llm_svc.complete.assert_awaited_once()
    kw = llm_svc.complete.await_args.kwargs
    assert kw["user_id"] == USER_ID
    assert kw["slot"] == "background"
    assert kw.get("request_model") is None
    assert kw.get("return_token_usage") is None


@pytest.mark.asyncio
async def test_bot_notes_uses_direct_complete_when_budget_gate_disabled(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        budget_gate,
        "local_gate_enabled",
        create_autospec(budget_gate.local_gate_enabled, return_value=False),
    )
    budget_fn = create_autospec(complete_mod._check_cash_budget_admission)
    claim_fn = create_autospec(complete_mod.claim_journal_invocation)
    monkeypatch.setattr(complete_mod, "_check_cash_budget_admission", budget_fn)
    monkeypatch.setattr(complete_mod, "claim_journal_invocation", claim_fn)

    llm_svc = create_autospec(LLMService, instance=True)
    llm_svc.complete.return_value = bot_notes.BotNotesSchema(notes="Direct path notes.")
    monkeypatch.setattr(server_runtime, "llm_service", llm_svc, raising=False)

    write_notes_fn = create_autospec(bots_db.write_notes, return_value=True)
    monkeypatch.setattr(
        bots_db,
        "notes_state",
        create_autospec(
            bots_db.notes_state,
            return_value={"description": "", "mark": None, "messages": 3},
        ),
    )
    monkeypatch.setattr(
        bots_db,
        "persons_messages",
        create_autospec(bots_db.persons_messages, return_value=["a", "b", "c"]),
    )
    monkeypatch.setattr(bots_db, "write_notes", write_notes_fn)

    await bot_notes.keep_notes_current(BOT_ID, USER_ID, THREAD_ID)

    budget_fn.assert_not_awaited()
    claim_fn.assert_not_awaited()
    llm_svc.complete.assert_awaited_once()
    kw = llm_svc.complete.await_args.kwargs
    assert kw["user_id"] == USER_ID
    assert kw["slot"] == "background"
    assert kw.get("request_model") is None
    assert kw.get("return_token_usage") is None
    write_notes_fn.assert_awaited_once_with(
        BOT_ID,
        USER_ID,
        THREAD_ID,
        was="",
        was_mark=None,
        mark=3,
        notes="Direct path notes.",
    )


@pytest.mark.asyncio
async def test_bot_suggest_uses_direct_complete_when_budget_gate_disabled(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        budget_gate,
        "local_gate_enabled",
        create_autospec(budget_gate.local_gate_enabled, return_value=False),
    )
    budget_fn = create_autospec(complete_mod._check_cash_budget_admission)
    claim_fn = create_autospec(complete_mod.claim_journal_invocation)
    monkeypatch.setattr(complete_mod, "_check_cash_budget_admission", budget_fn)
    monkeypatch.setattr(complete_mod, "claim_journal_invocation", claim_fn)

    llm_svc = create_autospec(LLMService, instance=True)
    llm_svc.complete.return_value = bot_suggest.BotNamesSchema(
        names=[bot_suggest._SuggestedName(name="Mira", handle="mira")],
        workspace=None,
    )
    monkeypatch.setattr(server_runtime, "llm_service", llm_svc, raising=False)
    monkeypatch.setattr(
        bots_db,
        "list_handles",
        create_autospec(bots_db.list_handles, return_value=set()),
    )
    monkeypatch.setattr(
        bot_suggest,
        "get_workspaces_for_user",
        create_autospec(bot_suggest.get_workspaces_for_user, return_value=([], 0)),
    )

    out = await bot_suggest.suggest_bot_names(USER_ID, "Track semiconductor earnings")

    assert [(s.name, s.handle) for s in out.suggestions] == [("Mira", "mira")]
    budget_fn.assert_not_awaited()
    claim_fn.assert_not_awaited()
    llm_svc.complete.assert_awaited_once()
    kw = llm_svc.complete.await_args.kwargs
    assert kw["user_id"] == USER_ID
    assert kw["slot"] == "background"
    assert kw.get("request_model") is None
    assert kw.get("return_token_usage") is None


# ---------------------------------------------------------------------------
# 5. Colleague turns & computer CLI tokens blocked by existing session auth
#    and workspace ownership
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("reach", ["workspace", "all"])
async def test_colleague_cannot_create_bot_targeting_colleagues_workspace(
    monkeypatch: pytest.MonkeyPatch,
    reach: str,
):
    monkeypatch.setattr(
        bots_service,
        "user_feature_enabled",
        create_autospec(bots_service.user_feature_enabled, return_value=True),
    )
    monkeypatch.setattr(
        bots_service,
        "get_workspace",
        create_autospec(
            bots_service.get_workspace,
            return_value={
                "workspace_id": WS_ID,
                "user_id": COLLEAGUE_ID,
                "name": "Colleague Semis",
                "config": {},
            },
        ),
    )
    insert_fn = create_autospec(bots_db.insert_bot)
    monkeypatch.setattr(bots_db, "insert_bot", insert_fn)
    monkeypatch.setattr(
        server_api,
        "get_user_id_any_state",
        create_autospec(server_api.get_user_id_any_state, return_value=USER_ID),
    )
    monkeypatch.setattr(
        server_api,
        "admit_caller",
        create_autospec(server_api.admit_caller, return_value=None),
    )

    app = FastAPI()
    app.include_router(bots_app.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/bots",
            json={
                "name": "Mira",
                "handle": "mira",
                "description": "Watch semis.",
                "reach": reach,
                "workspace_id": WS_ID,
            },
        )
    assert resp.status_code == 404
    assert resp.json()["detail"]["type"] == "workspace_not_found"
    insert_fn.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["supabase", "local"])
async def test_computer_cli_token_rejected_by_real_session_auth(
    monkeypatch: pytest.MonkeyPatch,
    auth_mode: str,
):
    """POST /api/v1/bots uses CurrentUserId; real session verification rejects ``lac1.`` CLI tokens."""
    token = f"{cli_tokens.PREFIX}.{COMPUTER_ID}.{secrets.token_urlsafe(32)}"
    assert cli_tokens.is_cli_token(token)
    assert computer_token_core.parse(token, cli_tokens.PREFIX)[0] == COMPUTER_ID

    monkeypatch.setattr(server_api, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", auth_mode)
    if auth_mode == "supabase":
        monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
        monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "sb_publishable_test")
        # Only skip remote /auth/v1/settings HTTP readiness check; keep real
        # verify_dalton_bearer -> verify_dalton_token -> jwt_bearer._decode_token.
        monkeypatch.setattr(
            dalton_auth,
            "_ensure_dalton_auth_ready",
            create_autospec(dalton_auth._ensure_dalton_auth_ready, return_value=None),
        )
    else:
        monkeypatch.setenv("JWT_SIGNING_SECRET", "unit-test-local-jwt-secret-32-bytes")

    create_fn = create_autospec(bots_service.create_bot)
    monkeypatch.setattr(bots_service, "create_bot", create_fn)

    app = FastAPI()
    app.include_router(bots_app.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/bots",
            headers={"Authorization": f"Bearer {token}"},
            json={"name": "Mira", "handle": "mira", "description": "Watch semis."},
        )
    assert resp.status_code == 401
    create_fn.assert_not_awaited()
