"""Unit tests for Lane 686 Step 2d: ledger tagging, team budget exclusion, and personal API cap.

All test doubles use ``unittest.mock.create_autospec`` (no signature-swallowing mocks).

Covers:
1. Per-call & journal ledger tagging (`credential_scope` propagation through
   `client_identity`, `PerCallTokenTracker`, `calculate_cost_from_per_call_records`,
   `make_api_call`, and `dalton_complete` for both success and billed parse failure).
2. Team budget exclusion (§4.2) and single-precision personal API spend calculation.
3. Admission order (§4.1 rule 5), Core (`DALTON_BUDGET_GATE=0`) personal cap
   enforcement, and unpriced personal BYOK exemption.
4. Shared workspace (Alice & Bob pay their own ledgers) & automations (personal
   automation reusing `resolve_automation_probe_model` + `llm_model_system_only`;
   company automation / `/internal/llm/complete` / dedup always team).
5. `dalton_complete(model=...)` explicit model using the actual built client via
   `notify_resolved_complete_model`, explicit `team`/`personal` writeback on
   settlement, and HTTP 429 `dalton_personal_api_budget` when `raise_on_error=True`.
6. `DaltonCreditLease` per-call client ownership checks:
   - Personal API denial blocks ONLY priced personal API calls (never team or OAuth).
   - Team cash denial blocks ONLY team calls (never personal API or OAuth).
   - `personal_api_daily_cap_usd == 0` blocks the very first priced personal call.
   - Pure-personal turns perform zero DB queries on idle `_tick()`.
   - `DaltonCreditLease` meters team cash (`cash_usd_total()`, platform + team BYOK,
     excluding personal BYOK) while upstream `CreditLease` uses `platform_usd_total()`.
7. Personal API cap HTTP API: interactive web session required (`X-Service-Token` -> 403),
   member reads/writes own cap (null = unlimited), admin reads member's cap via `/members`,
   and `PUT /members/{id}/budget` rejects `personal_api_daily_cap_usd` (422).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, create_autospec
from uuid import uuid4

import psycopg
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langgraph.errors import GraphInterrupt
from pydantic import BaseModel

from harness.agent.middleware.credit_gate import (
    _ACQUIRE_MIN_SPACING_SECONDS,
    _ACQUIRE_RETRY_BACKOFF_SECONDS,
    CreditGateMiddleware,
    CreditGateState,
    CreditLease,
    CreditStopError,
    LeaseVerdict,
    current_credit_gate,
)
from harness.agent.middleware.model_resilience import ModelResilienceMiddleware
from src.dalton.app import router as dalton_router_mod
from src.dalton.budget import gate as budget_gate
from src.dalton.budget import port as budget_port
from src.dalton.budget import service as budget_service
from src.dalton.budget.lease import DaltonCreditLease
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database import budget as budget_db
from src.dalton.database import members as members_db
from src.dalton.llm import complete as complete_mod
from src.dalton.llm.client_identity import (
    extract_client_billing_identity,
    stamp_client_credential_metadata,
)
from src.dalton.personal_credentials import CredentialOwner
from src.server.dependencies import usage_limits
from src.server.services.shared_workspaces.turn import TurnIdentity
from src.server.utils.api import get_current_user_id
from src.utils.tracking.core import calculate_cost_from_per_call_records
from src.utils.tracking.per_call_token_tracker import PerCallTokenTracker

ALICE_ID = "user-alice-2d"
BOB_ID = "user-bob-2d"
TEAM_OWNER_ID = COMPANY_SYSTEM_USER_ID


def _make_llm_result(
    model_name: str, input_tokens: int = 1000, output_tokens: int = 500
) -> LLMResult:
    msg = AIMessage(
        content="ok",
        usage_metadata={
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        },
        response_metadata={"model_name": model_name},
    )
    return LLMResult(generations=[[ChatGeneration(message=msg)]])


def _make_autospec_db(
    *, fetchone_value: dict[str, Any] | None = None
) -> tuple[Any, Any, Any]:
    """Build autospecced psycopg AsyncConnection + AsyncCursor (matches test_budget_team_fields)."""
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False
    cur.execute.return_value = None
    cur.fetchone.return_value = fetchone_value
    conn.cursor.return_value = cur

    @asynccontextmanager
    async def _tx_cm(*_args: Any, **_kwargs: Any):
        yield None

    conn.transaction.side_effect = _tx_cm

    @asynccontextmanager
    async def _yield_conn(*_args: Any, **_kwargs: Any):
        yield conn

    get_conn = create_autospec(budget_port.get_db_connection, side_effect=_yield_conn)
    return get_conn, conn, cur


def _make_autospec_tracker(
    *,
    platform_usd: float = 0.0,
    cash_usd: float = 0.0,
    personal_api_usd: Decimal | float = Decimal("0"),
) -> Any:
    tracker = create_autospec(PerCallTokenTracker, instance=True)
    tracker.platform_usd_total.return_value = platform_usd
    tracker.cash_usd_total.return_value = cash_usd
    tracker.personal_api_usd_total.return_value = (
        personal_api_usd
        if isinstance(personal_api_usd, Decimal)
        else Decimal(str(personal_api_usd))
    )
    return tracker


def _make_autospec_llm_client(metadata: dict[str, Any]) -> Any:
    client = create_autospec(BaseChatModel, instance=True)
    client.metadata = dict(metadata)
    return client


def _make_autospec_llm_service(complete_side_effect: Any) -> Any:
    from src.server.services.llm.service import LLMService

    svc = create_autospec(LLMService, instance=True)
    svc.complete.side_effect = complete_side_effect
    return svc


# ---------------------------------------------------------------------------
# 1. Per-call tracking, pricing split, unpriced personal BYOK, and precision
# ---------------------------------------------------------------------------


def test_per_call_tracker_splits_team_cash_vs_personal_api_and_marks_unpriced():
    """PerCallTokenTracker & core pricing propagate `credential_scope`, keep
    `_advance_pricing()` returning the upstream 2-tuple, split team cash vs
    priced personal BYOK, and mark unpriced personal BYOK `unpriced=True` ($0)
    without setting `pricing_failed`."""
    tracker = PerCallTokenTracker()

    # 1. Priced personal BYOK call (deepseek-flash has a pricing card)
    r1 = uuid4()
    tracker.on_chat_model_start(
        {},
        [],
        run_id=r1,
        metadata={
            "billing_type": "byok",
            "manifest_model": "deepseek-flash",
            "pricing_model_id": "deepseek-flash",
            "pricing_provider": "deepseek",
            "credential_scope": "personal",
        },
    )
    tracker.on_llm_end(_make_llm_result("deepseek-flash", 100_000, 50_000), run_id=r1)

    # 2. Unpriced personal BYOK call (private vLLM model with no pricing card)
    r2 = uuid4()
    tracker.on_chat_model_start(
        {},
        [],
        run_id=r2,
        metadata={
            "billing_type": "byok",
            "manifest_model": "my-private-unpriced-model",
            "pricing_model_id": "my-private-unpriced-model",
            "pricing_provider": "custom-private",
            "credential_scope": "personal",
        },
    )
    tracker.on_llm_end(
        _make_llm_result("my-private-unpriced-model", 50_000, 10_000), run_id=r2
    )

    # 3. Team BYOK call (same priced model, team scope)
    r3 = uuid4()
    tracker.on_chat_model_start(
        {},
        [],
        run_id=r3,
        metadata={
            "billing_type": "byok",
            "manifest_model": "deepseek-flash",
            "pricing_model_id": "deepseek-flash",
            "pricing_provider": "deepseek",
            "credential_scope": "team",
        },
    )
    tracker.on_llm_end(_make_llm_result("deepseek-flash", 100_000, 50_000), run_id=r3)

    # 4. Personal OAuth subscription call
    r4 = uuid4()
    tracker.on_chat_model_start(
        {},
        [],
        run_id=r4,
        metadata={
            "billing_type": "oauth",
            "manifest_model": "gpt-5.4-oauth",
            "pricing_model_id": "gpt-5.4",
            "pricing_provider": "codex-oauth",
            "credential_scope": "personal",
        },
    )
    tracker.on_llm_end(_make_llm_result("gpt-5.4", 20_000, 5_000), run_id=r4)

    records = tracker.get_per_call_records()
    assert [rec.get("credential_scope") for rec in records] == [
        "personal",
        "personal",
        "team",
        "personal",
    ]

    priced = calculate_cost_from_per_call_records(records)
    per_call = priced["per_call_costs"]
    assert len(per_call) == 4
    assert per_call[0]["credential_scope"] == "personal"
    assert per_call[0]["cost"] > 0
    assert "unpriced" not in per_call[0]
    assert "pricing_failed" not in per_call[0]

    # Unpriced personal BYOK: $0, unpriced=True, NEVER pricing_failed
    assert per_call[1]["credential_scope"] == "personal"
    assert per_call[1]["cost"] == 0.0
    assert per_call[1]["unpriced"] is True
    assert "pricing_failed" not in per_call[1]
    assert "pricing_failed" not in priced

    # Team BYOK
    assert per_call[2]["credential_scope"] == "team"
    assert per_call[2]["cost"] == pytest.approx(per_call[0]["cost"])

    # Upstream 2-tuple contract preserved on _advance_pricing()
    adv = tracker._advance_pricing()
    assert isinstance(adv, tuple) and len(adv) == 2

    # Tracker running totals: team cash excludes personal calls; personal API excludes team & unpriced
    assert tracker.cash_usd_total() == pytest.approx(per_call[2]["cost"])
    assert tracker.personal_api_usd_total() == Decimal(str(per_call[0]["cost"]))
    assert tracker.platform_usd_total() == 0.0


def test_team_notional_and_provider_breakdown_exclude_personal_and_keep_full_precision():
    """Personal OAuth & personal BYOK are excluded from team subscription notional (#998)
    and team provider breakdown, while `compute_personal_api_spend_from_rows` shares the
    exact Decimal splitter with no premature rounding."""
    tu_rows = [
        {
            "token_usage": {
                "per_call_costs": [
                    {
                        "model_name": "gpt-5.4-oauth",
                        "billing_type": "oauth",
                        "credential_scope": "personal",
                        "notional_cost": 12.50,
                        "cost": 0.0,
                    },
                    {
                        "model_name": "gpt-5.4-oauth",
                        "billing_type": "oauth",
                        "credential_scope": "team",
                        "notional_cost": 3.25,
                        "cost": 0.0,
                    },
                    {
                        "model_name": "deepseek-flash",
                        "billing_type": "byok",
                        "credential_scope": "personal",
                        "cost": "0.4200004",
                    },
                    {
                        "model_name": "my-private-model",
                        "billing_type": "byok",
                        "credential_scope": "personal",
                        "cost": 0.0,
                        "unpriced": True,
                    },
                ]
            }
        }
    ]
    journal_rows = [
        {
            "user_id": ALICE_ID,
            "state": "done",
            "model_key": "gpt-5.4-oauth",
            "provider": "codex-oauth",
            "billing_type": "oauth",
            "credential_scope": "personal",
            "cash_usd": Decimal("0"),
            "notional_usd": Decimal("9.00"),
            "usage": {},
        },
        {
            "user_id": ALICE_ID,
            "state": "done",
            "model_key": "deepseek-flash",
            "provider": "deepseek",
            "billing_type": "byok",
            "credential_scope": "personal",
            "cash_usd": Decimal("0.1800006"),
            "notional_usd": Decimal("0"),
            "usage": {},
        },
    ]

    assert budget_service.compute_subscription_notional_usd(tu_rows) == Decimal("3.250000")

    breakdown = budget_service.compute_provider_breakdown(tu_rows, journal_rows)
    assert "deepseek" not in breakdown
    assert breakdown["codex-oauth"]["notional_usd"] == pytest.approx(3.25)
    assert breakdown["codex-oauth"]["calls"] == 1

    # Full unrounded Decimal precision preserved: 0.4200004 + 0.1800006 == 0.6000010
    personal_total, has_unpriced = budget_service.compute_personal_api_spend_from_rows(
        tu_rows, journal_rows, user_id=ALICE_ID
    )
    assert personal_total == Decimal("0.6000010")
    assert has_unpriced is True


# ---------------------------------------------------------------------------
# 2. Assertion ③ + Item 5: dalton_complete explicit model via pre-send gate,
#    explicit team/personal settlement, billed parse failure, and 429 on raise_on_error
# ---------------------------------------------------------------------------


class _StrictReply(BaseModel):
    answer: int


@pytest.mark.asyncio
async def test_dalton_complete_explicit_model_uses_actual_client_for_admission_and_journal(
    monkeypatch: pytest.MonkeyPatch,
):
    """Assertion ③ + Item 5:
    - Explicit `model=` uses the actual built client delivered via
      `notify_resolved_complete_model` for admission and journal claim.
    - Both personal success and personal billed parse-failure write `credential_scope='personal'`.
    - Team calls explicitly write `credential_scope='team'` on settlement.
    - Personal API cap exhaustion with `raise_on_error=True` raises HTTP 429
      `type='dalton_personal_api_budget'`.
    """
    from src.dalton import credentials as dalton_creds
    from src.llms.api_call import _record_collected_usage, _track_upstream_call

    claimed_calls: list[dict[str, Any]] = []
    done_calls: list[dict[str, Any]] = []
    failed_calls: list[dict[str, Any]] = []
    admit_scopes: list[str] = []

    monkeypatch.setattr(
        dalton_creds,
        "get_team_credential_owner_id",
        create_autospec(dalton_creds.get_team_credential_owner_id, return_value=TEAM_OWNER_ID),
    )
    monkeypatch.setattr(
        complete_mod,
        "inspect_journal_state",
        create_autospec(
            complete_mod.inspect_journal_state,
            side_effect=AsyncMock(return_value=("proceed", None)),
        ),
    )

    async def _fake_claim(**kwargs: Any) -> tuple[str, dict[str, Any]]:
        claimed_calls.append(dict(kwargs))
        return ("claimed", {"attempt": 1})

    async def _fake_done(invocation_id: str, **kwargs: Any) -> dict[str, Any]:
        done_calls.append({"invocation_id": invocation_id, **kwargs})
        return {"invocation_id": invocation_id}

    async def _fake_failed(invocation_id: str, **kwargs: Any) -> dict[str, Any]:
        failed_calls.append({"invocation_id": invocation_id, **kwargs})
        return {"invocation_id": invocation_id}

    async def _fake_admit(user_id: str, **kwargs: Any) -> tuple[bool, str | None, str | None, Any]:
        scope = kwargs.get("credential_scope", "team")
        admit_scopes.append(scope)
        return (True, None, None, None)

    monkeypatch.setattr(
        complete_mod,
        "claim_journal_invocation",
        create_autospec(complete_mod.claim_journal_invocation, side_effect=_fake_claim),
    )
    monkeypatch.setattr(
        complete_mod,
        "complete_journal_done",
        create_autospec(complete_mod.complete_journal_done, side_effect=_fake_done),
    )
    monkeypatch.setattr(
        complete_mod,
        "complete_journal_failed",
        create_autospec(complete_mod.complete_journal_failed, side_effect=_fake_failed),
    )
    orig_admit_fn = complete_mod._check_cash_budget_admission
    monkeypatch.setattr(
        complete_mod,
        "_check_cash_budget_admission",
        create_autospec(orig_admit_fn, side_effect=_fake_admit),
    )
    monkeypatch.setattr(
        complete_mod,
        "record_provider_event",
        create_autospec(complete_mod.record_provider_event, side_effect=AsyncMock()),
    )

    personal_llm = _make_autospec_llm_client(
        {
            "pricing_model_id": "deepseek-flash",
            "pricing_provider": "deepseek",
            "billing_type": "byok",
            "credential_scope": "personal",
            "credential_owner_id": ALICE_ID,
        }
    )
    team_llm = _make_autospec_llm_client(
        {
            "pricing_model_id": "deepseek-flash",
            "pricing_provider": "deepseek",
            "billing_type": "platform",
            "credential_scope": "team",
            "credential_owner_id": TEAM_OWNER_ID,
        }
    )

    # --- Part A: Explicit model= resolved to personal client via pre-send callback ---
    async def _personal_complete(*_args: Any, **_kwargs: Any) -> tuple[str, dict[str, int]]:
        await complete_mod.notify_resolved_complete_model("deepseek-flash", personal_llm)
        ident = extract_client_billing_identity(personal_llm)
        with _track_upstream_call(**ident) as cap:
            usage = {"input_tokens": 100_000, "output_tokens": 50_000, "total_tokens": 150_000}
            _record_collected_usage(usage, capture=cap)
        return "hello", usage

    res_ok = await complete_mod.dalton_complete(
        _make_autospec_llm_service(_personal_complete),
        user_id=ALICE_ID,
        model="deepseek-flash",
        system_prompt="sys",
        user_prompt="hi",
        purpose="unit_test_personal_ok",
        raise_on_error=False,
    )
    assert res_ok.ok is True
    assert res_ok.credential_scope == "personal"
    assert res_ok.cash_usd > 0
    assert admit_scopes[-1] == "personal"
    assert claimed_calls[-1]["credential_scope"] == "personal"
    assert done_calls[-1]["credential_scope"] == "personal"
    assert done_calls[-1]["call_records"][0]["credential_scope"] == "personal"

    # --- Part B: Explicit model= with is_byok=False resolves to TEAM client -> team admission & explicit team writeback ---
    async def _team_complete(*_args: Any, **_kwargs: Any) -> tuple[str, dict[str, int]]:
        await complete_mod.notify_resolved_complete_model("deepseek-flash", team_llm)
        ident = extract_client_billing_identity(team_llm)
        with _track_upstream_call(**ident) as cap:
            usage = {"input_tokens": 20_000, "output_tokens": 10_000, "total_tokens": 30_000}
            _record_collected_usage(usage, capture=cap)
        return "team-hi", usage

    res_team = await complete_mod.dalton_complete(
        _make_autospec_llm_service(_team_complete),
        user_id=ALICE_ID,
        model="deepseek-flash",
        is_byok=False,
        system_prompt="sys",
        user_prompt="team",
        purpose="unit_test_team_ok",
        raise_on_error=False,
    )
    assert res_team.ok is True
    assert res_team.credential_scope == "team"
    assert admit_scopes[-1] == "team"
    assert claimed_calls[-1]["credential_scope"] == "team"
    assert done_calls[-1]["credential_scope"] == "team"

    # --- Part C: Billed parse failure on personal API call ---
    async def _parse_fail_complete(*_args: Any, **_kwargs: Any) -> Any:
        await complete_mod.notify_resolved_complete_model("deepseek-flash", personal_llm)
        ident = extract_client_billing_identity(personal_llm)
        with _track_upstream_call(**ident) as cap:
            usage = {"input_tokens": 80_000, "output_tokens": 20_000, "total_tokens": 100_000}
            _record_collected_usage(usage, capture=cap)
            raise ValueError("JSON parse failed: invalid schema")

    res_fail = await complete_mod.dalton_complete(
        _make_autospec_llm_service(_parse_fail_complete),
        user_id=ALICE_ID,
        model="deepseek-flash",
        system_prompt="sys",
        user_prompt="bad json",
        response_schema=_StrictReply,
        purpose="unit_test_personal_parse_fail",
        raise_on_error=False,
    )
    assert res_fail.ok is False
    assert res_fail.status == "indeterminate"
    assert res_fail.credential_scope == "personal"
    assert res_fail.cash_usd > 0
    assert failed_calls[-1]["credential_scope"] == "personal"
    assert failed_calls[-1]["call_records"][0]["credential_scope"] == "personal"

    # --- Part D: Personal cap exhausted + raise_on_error=True -> unified build_personal_api_budget_429 ---
    monkeypatch.setattr(complete_mod, "_check_cash_budget_admission", orig_admit_fn)
    monkeypatch.setattr(
        budget_gate,
        "check_personal_api_budget_admission",
        create_autospec(
            budget_gate.check_personal_api_budget_admission,
            side_effect=AsyncMock(return_value=(False, Decimal("1.00"), Decimal("1.25"), 1800)),
        ),
    )
    monkeypatch.setattr(
        complete_mod,
        "resolve_daily_limit_cooldown_locale",
        create_autospec(
            complete_mod.resolve_daily_limit_cooldown_locale,
            side_effect=AsyncMock(return_value="zh-CN"),
        ),
    )

    upstream_called = False

    async def _blocked_complete(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal upstream_called
        await complete_mod.notify_resolved_complete_model("deepseek-flash", personal_llm)
        upstream_called = True
        return "never", {}

    with pytest.raises(HTTPException) as exc_429:
        await complete_mod.dalton_complete(
            _make_autospec_llm_service(_blocked_complete),
            user_id=ALICE_ID,
            model="deepseek-flash",
            system_prompt="sys",
            user_prompt="blocked",
            purpose="unit_test_personal_429",
            raise_on_error=True,
        )
    assert exc_429.value.status_code == 429
    assert exc_429.value.detail["type"] == "dalton_personal_api_budget"
    assert exc_429.value.detail["cap_usd"] == 1.0
    assert exc_429.value.detail["spent_usd"] == 1.25
    assert exc_429.value.detail["retry_after"] == 1800
    assert exc_429.value.headers["Retry-After"] == "1800"
    assert exc_429.value.headers["X-RateLimit-Limit"] == "1000"
    assert exc_429.value.headers["X-RateLimit-Remaining"] == "0"
    assert upstream_called is False


# ---------------------------------------------------------------------------
# 3. Assertion ④: Unpriced personal model admitted even when personal cap is full
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_personal_cap_exhausted_blocks_priced_even_in_core_but_admits_unpriced_and_oauth(
    monkeypatch: pytest.MonkeyPatch,
):
    """Assertion ④ + §4.1 rule 5 + Item 1 (single `local_gate_enabled` entry):
    - Personal OAuth always admitted (skips all caps).
    - Priced personal BYOK enforces `personal_api_daily_cap_usd` even with
      `DALTON_BUDGET_GATE=0` (Core), raising 429 `type='dalton_personal_api_budget'`.
    - Unpriced personal BYOK is STILL admitted when personal API cap is full.
    """
    monkeypatch.setattr(budget_gate, "HOST_MODE", "oss")
    monkeypatch.setattr(
        budget_gate,
        "is_dalton_budget_gate_enabled",
        create_autospec(budget_gate.is_dalton_budget_gate_enabled, return_value=False),
    )
    monkeypatch.setattr(
        budget_gate,
        "check_personal_api_budget_admission",
        create_autospec(
            budget_gate.check_personal_api_budget_admission,
            side_effect=AsyncMock(return_value=(False, Decimal("1.00"), Decimal("1.05"), 3600)),
        ),
    )
    monkeypatch.setattr(
        budget_gate,
        "resolve_daily_limit_cooldown_locale",
        create_autospec(
            budget_gate.resolve_daily_limit_cooldown_locale,
            side_effect=AsyncMock(return_value="zh-CN"),
        ),
    )

    priced_cfg = SimpleNamespace(
        llm=SimpleNamespace(name="deepseek-flash"),
        llm_client=SimpleNamespace(
            metadata={
                "credential_scope": "personal",
                "billing_type": "byok",
                "pricing_model_id": "deepseek-flash",
                "pricing_provider": "deepseek",
            }
        ),
    )
    with budget_gate.admission_context_for_config(priced_cfg):
        assert budget_gate.local_gate_enabled() is False
        assert budget_gate.local_gate_enabled(include_personal=True) is True
        with pytest.raises(HTTPException) as exc_info:
            await usage_limits.enforce_credit_limit(ALICE_ID, byok=True)
    assert exc_info.value.status_code == 429
    assert exc_info.value.detail["type"] == "dalton_personal_api_budget"
    assert exc_info.value.detail["limit_kind"] == "personal_api"

    unpriced_cfg = SimpleNamespace(
        llm=SimpleNamespace(name="my-private-unpriced-model"),
        llm_client=SimpleNamespace(
            metadata={
                "credential_scope": "personal",
                "billing_type": "byok",
                "pricing_model_id": "my-private-unpriced-model",
                "pricing_provider": "custom-private",
            }
        ),
    )
    with budget_gate.admission_context_for_config(unpriced_cfg):
        await usage_limits.enforce_credit_limit(ALICE_ID, byok=True)

    oauth_cfg = SimpleNamespace(
        llm=SimpleNamespace(name="gpt-5.4-oauth"),
        llm_client=SimpleNamespace(
            metadata={
                "credential_scope": "personal",
                "billing_type": "oauth",
                "pricing_model_id": "gpt-5.4",
                "pricing_provider": "codex-oauth",
            }
        ),
    )
    with budget_gate.admission_context_for_config(oauth_cfg):
        await usage_limits.enforce_credit_limit(ALICE_ID, byok=True)


@pytest.mark.asyncio
async def test_dalton_complete_unpriced_personal_byok_admits_and_records_zero_no_floor(
    monkeypatch: pytest.MonkeyPatch,
):
    """Assertion ④ (complete path): Unpriced personal BYOK skips budget admission even
    when personal cap is exhausted, records `unpriced=True` and `$0` (no conservative floor)."""
    from src.dalton import credentials as dalton_creds
    from src.llms.api_call import _record_collected_usage, _track_upstream_call

    done_calls: list[dict[str, Any]] = []
    admit_mock = create_autospec(
        complete_mod._check_cash_budget_admission,
        side_effect=AsyncMock(
            return_value=(
                False,
                "dalton_personal_api_budget",
                "full",
                budget_gate.build_personal_api_budget_429(Decimal("1.00"), Decimal("1.00")),
            )
        ),
    )
    monkeypatch.setattr(
        dalton_creds,
        "get_team_credential_owner_id",
        create_autospec(dalton_creds.get_team_credential_owner_id, return_value=TEAM_OWNER_ID),
    )
    monkeypatch.setattr(complete_mod, "_check_cash_budget_admission", admit_mock)
    monkeypatch.setattr(
        complete_mod,
        "inspect_journal_state",
        create_autospec(
            complete_mod.inspect_journal_state,
            side_effect=AsyncMock(return_value=("proceed", None)),
        ),
    )
    monkeypatch.setattr(
        complete_mod,
        "claim_journal_invocation",
        create_autospec(
            complete_mod.claim_journal_invocation,
            side_effect=AsyncMock(return_value=("claimed", {"attempt": 1})),
        ),
    )

    async def _fake_done(invocation_id: str, **kwargs: Any) -> dict[str, Any]:
        done_calls.append({"invocation_id": invocation_id, **kwargs})
        return {"invocation_id": invocation_id}

    monkeypatch.setattr(
        complete_mod,
        "complete_journal_done",
        create_autospec(complete_mod.complete_journal_done, side_effect=_fake_done),
    )

    unpriced_llm = _make_autospec_llm_client(
        {
            "pricing_model_id": "my-private-unpriced-model",
            "pricing_provider": "custom-private",
            "billing_type": "byok",
            "credential_scope": "personal",
            "credential_owner_id": ALICE_ID,
        }
    )

    async def _unpriced_complete(*_args: Any, **_kwargs: Any) -> tuple[str, dict[str, int]]:
        await complete_mod.notify_resolved_complete_model(
            "my-private-unpriced-model", unpriced_llm
        )
        ident = extract_client_billing_identity(unpriced_llm)
        with _track_upstream_call(**ident) as cap:
            usage = {"input_tokens": 50_000, "output_tokens": 10_000, "total_tokens": 60_000}
            _record_collected_usage(usage, capture=cap)
        return "ok", usage

    res = await complete_mod.dalton_complete(
        _make_autospec_llm_service(_unpriced_complete),
        user_id=ALICE_ID,
        model="my-private-unpriced-model",
        system_prompt="sys",
        user_prompt="hi",
        purpose="unit_test_unpriced_personal",
        raise_on_error=False,
    )
    assert res.ok is True
    assert res.cash_usd == 0.0
    assert res.credential_scope == "personal"
    assert res.usage.get("unpriced") is True
    assert "pricing_failed" not in res.usage
    assert "conservative_floor_usd" not in res.usage
    assert admit_mock.await_count == 0
    assert done_calls[-1]["credential_scope"] == "personal"
    assert done_calls[-1]["cash_usd"] == Decimal("0")
    assert done_calls[-1]["call_records"][0]["usage"]["unpriced"] is True


# ---------------------------------------------------------------------------
# 4. Assertion ①: Shared workspace Alice & Bob pay their own ledgers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shared_workspace_alice_and_bob_pay_their_own_ledgers(
    monkeypatch: pytest.MonkeyPatch,
):
    """Assertion ①: In a shared workspace, Alice and Bob's turns each resolve
    `recorded_as == sender` and check/charge their own personal vs team budgets."""
    from src.server.database import shared_workspaces as sw_db
    from src.server.services.shared_workspaces import turn as turn_mod

    monkeypatch.setattr(
        turn_mod,
        "is_holder",
        create_autospec(sw_db.is_holder, return_value=True),
    )
    monkeypatch.setattr(
        sw_db,
        "shared_of_holder",
        create_autospec(
            sw_db.shared_of_holder,
            side_effect=AsyncMock(return_value=SimpleNamespace(org_id="org-shared-1")),
        ),
    )

    alice_id = await TurnIdentity.of(ALICE_ID, "ws-holder-1")
    bob_id = await TurnIdentity.of(BOB_ID, "ws-holder-1")
    assert alice_id.shared is True
    assert bob_id.shared is True
    assert alice_id.recorded_as == ALICE_ID
    assert bob_id.recorded_as == BOB_ID

    checked_users: list[str] = []

    async def _fake_personal_check(uid: str) -> tuple[bool, Decimal | None, Decimal, int]:
        checked_users.append(uid)
        if uid == ALICE_ID:
            return False, Decimal("0.50"), Decimal("0.60"), 1200
        return True, Decimal("10.00"), Decimal("0.10"), 1200

    monkeypatch.setattr(budget_gate, "HOST_MODE", "oss")
    monkeypatch.setattr(
        budget_gate,
        "check_personal_api_budget_admission",
        create_autospec(
            budget_gate.check_personal_api_budget_admission,
            side_effect=_fake_personal_check,
        ),
    )
    monkeypatch.setattr(
        budget_gate,
        "resolve_daily_limit_cooldown_locale",
        create_autospec(
            budget_gate.resolve_daily_limit_cooldown_locale,
            side_effect=AsyncMock(return_value="en-US"),
        ),
    )

    personal_cfg = SimpleNamespace(
        llm=SimpleNamespace(name="deepseek-flash"),
        llm_client=SimpleNamespace(
            metadata={
                "credential_scope": "personal",
                "billing_type": "byok",
                "pricing_model_id": "deepseek-flash",
                "pricing_provider": "deepseek",
            }
        ),
    )

    with budget_gate.admission_context_for_config(personal_cfg):
        with pytest.raises(HTTPException) as alice_exc:
            await usage_limits.enforce_credit_limit(alice_id.recorded_as, byok=True)
    assert alice_exc.value.status_code == 429
    assert alice_exc.value.detail["type"] == "dalton_personal_api_budget"

    with budget_gate.admission_context_for_config(personal_cfg):
        await usage_limits.enforce_credit_limit(bob_id.recorded_as, byok=True)

    assert checked_users == [ALICE_ID, BOB_ID]


# ---------------------------------------------------------------------------
# 5. Assertion ② + Item 6: Automation admission reuses resolve_automation_probe_model
#    and respects llm_model_system_only
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_automation_admission_reuses_probe_model_and_system_only(
    monkeypatch: pytest.MonkeyPatch,
):
    """Assertion ② + Item 6:
    - Personal automation reuses `resolve_automation_probe_model` and forwards
      `llm_model_system_only=True` as `ignore_custom_models=True`.
    - Company automation (`COMPANY_SYSTEM_USER_ID`) always resolves `team`.
    """
    from src.dalton import credentials as dalton_creds
    from src.dalton import personal_credentials as pc
    from src.dalton.services import automation_subscription_fallback as auto_fb
    from src.server.services.llm import user_models

    monkeypatch.setattr(
        dalton_creds,
        "get_team_credential_owner_id",
        create_autospec(dalton_creds.get_team_credential_owner_id, return_value=TEAM_OWNER_ID),
    )

    probe_calls: list[dict[str, Any]] = []

    async def _spy_probe(
        uid: str, req_model: str | None, *, ignore_custom_models: bool = False
    ) -> tuple[str | None, dict[str, Any], dict[str, Any]]:
        probe_calls.append(
            {"user_id": uid, "request_model": req_model, "ignore_custom_models": ignore_custom_models}
        )
        return req_model or "deepseek-flash", {}, {}

    monkeypatch.setattr(
        auto_fb,
        "resolve_automation_probe_model",
        create_autospec(auto_fb.resolve_automation_probe_model, side_effect=_spy_probe),
    )

    classify_calls: list[dict[str, Any]] = []

    async def _spy_classify(
        uid: str,
        model_name: str,
        _pref_cache: dict | None = None,
        ignore_custom_models: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        classify_calls.append(
            {"user_id": uid, "model_name": model_name, "ignore_custom_models": ignore_custom_models}
        )
        return user_models.ModelSource.SYSTEM, {
            "provider": "deepseek",
            "model_id": "deepseek-flash",
        }

    monkeypatch.setattr(
        user_models,
        "classify_model",
        create_autospec(user_models.classify_model, side_effect=_spy_classify),
    )

    async def _fake_resolve_owner(
        actor: str | None, provider: str | None, **kwargs: Any
    ) -> CredentialOwner:
        if actor == ALICE_ID:
            return CredentialOwner(
                owner_kind="personal",
                owner_user_id=ALICE_ID,
                billing_type="byok",
                holding_provider="deepseek",
            )
        return CredentialOwner(
            owner_kind="team",
            owner_user_id=TEAM_OWNER_ID,
            billing_type="byok",
            holding_provider="deepseek",
        )

    monkeypatch.setattr(
        pc,
        "resolve_credential_owner",
        create_autospec(pc.resolve_credential_owner, side_effect=_fake_resolve_owner),
    )

    # Personal automation with llm_model_system_only=True
    alice_firing = SimpleNamespace(
        automation={"user_id": ALICE_ID, "llm_model": None},
        has_model_snapshot=True,
        llm_model=None,
        llm_model_system_only=True,
    )
    async with budget_gate.automation_admission_context(ALICE_ID, alice_firing) as info_alice:
        assert info_alice.credential_scope == "personal"
        assert info_alice.billing_type == "byok"
        assert info_alice.priced is True
    assert probe_calls[-1] == {
        "user_id": ALICE_ID,
        "request_model": None,
        "ignore_custom_models": True,
    }
    assert classify_calls[-1]["ignore_custom_models"] is True

    # Company automation -> always team (never calls probe/resolve)
    company_firing = SimpleNamespace(
        automation={"user_id": COMPANY_SYSTEM_USER_ID, "llm_model": "deepseek-flash"},
        has_model_snapshot=True,
        llm_model="deepseek-flash",
        llm_model_system_only=False,
    )
    async with budget_gate.automation_admission_context(
        COMPANY_SYSTEM_USER_ID, company_firing
    ) as info_co:
        assert info_co.credential_scope == "team"

    client_obj = SimpleNamespace(metadata={})
    stamp_client_credential_metadata(client_obj, owner_kind="team", owner_user_id=TEAM_OWNER_ID)
    assert extract_client_billing_identity(client_obj)["credential_scope"] == "team"


# ---------------------------------------------------------------------------
# 6. Items 2, 3, 4: DaltonCreditLease per-call scope isolation, cap==0 first call,
#    non-polling pure-personal refresher, and restored CreditGateState.spend
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dalton_credit_lease_per_call_isolation_zero_cap_and_no_personal_polling(
    monkeypatch: pytest.MonkeyPatch,
):
    """Items 2, 3, 4:
    1. Personal API cap == $0 blocks the VERY FIRST priced personal BYOK call.
    2. Personal API denial blocks ONLY priced personal API calls — sibling team
       subagent and personal OAuth calls on the SAME lease proceed unblocked.
    3. Team denial blocks ONLY team calls — personal calls on the SAME lease proceed.
    4. Pure-personal turns do NOT poll Postgres during `_tick()`.
    5. Ordinary team `CreditGateState.spend()` uses `platform_usd_total()` (not `cash_usd_total()`).
    """
    get_conn, _conn, _cur = _make_autospec_db(fetchone_value={"personal_usage_usd": Decimal("0")})
    monkeypatch.setattr(budget_port, "get_db_connection", get_conn)
    monkeypatch.setattr(
        budget_port,
        "acquire_budget_advisory_lock",
        create_autospec(budget_port.acquire_budget_advisory_lock, side_effect=AsyncMock()),
    )
    monkeypatch.setattr(
        budget_port,
        "resolve_user_budget_config",
        create_autospec(
            budget_port.resolve_user_budget_config,
            side_effect=AsyncMock(
                return_value={
                    "user_id": ALICE_ID,
                    "timezone": "UTC",
                    "personal_api_daily_cap_usd": Decimal("0"),  # Cap == $0!
                    "daily_cap_usd": Decimal("10.00"),
                    "default_task_cap_usd": None,
                    "unattended_cash_daily_cap_usd": Decimal("0"),
                    "configured": True,
                }
            ),
        ),
    )
    monkeypatch.setattr(
        budget_port,
        "fetch_personal_api_spend_today",
        create_autospec(
            budget_port.fetch_personal_api_spend_today,
            side_effect=AsyncMock(
                return_value={
                    "conversation_usd": Decimal("0"),
                    "journal_usd": Decimal("0"),
                    "total_usd": Decimal("0"),
                    "has_unpriced": False,
                }
            ),
        ),
    )
    monkeypatch.setattr(
        budget_port,
        "resolve_daily_limit_cooldown_locale",
        create_autospec(
            budget_port.resolve_daily_limit_cooldown_locale,
            side_effect=AsyncMock(return_value="zh-CN"),
        ),
    )

    port = budget_port.LocalBudgetPort()

    # Check Item 2: DaltonCreditLease meters team cash (platform + team BYOK, excluding personal BYOK)
    # matching bc080ce36 / dalton_cash_usd, while upstream CreditLease still uses platform_usd_total().
    team_tracker = _make_autospec_tracker(platform_usd=0.25, cash_usd=1.50, personal_api_usd=Decimal("0"))
    personal_tracker = _make_autospec_tracker(
        platform_usd=0.0, cash_usd=0.0, personal_api_usd=Decimal("0.35")
    )
    lease = DaltonCreditLease(
        recorded_as=ALICE_ID,
        sender=ALICE_ID,
        run_ref="run-per-call-1",
        port=port,
        is_byok=True,
        credential_scope="personal",
        enforce_team_cash=True,
        ceiling_credits=5000.0,
    )
    main_gate = CreditGateState(
        run_ref="run-per-call-1", kind="run", port=port, lease=lease, tracker=personal_tracker
    )
    child_gate = main_gate.spawn_child(
        run_ref="task-child-team", tracker=team_tracker, tool_tracker=None
    )
    assert child_gate.spend() == pytest.approx(1500.0)  # team BYOK cash_usd_total (1.50 * 1000)!
    assert main_gate.spend() == pytest.approx(0.0)  # personal BYOK excluded from team spend!

    upstream_lease = CreditLease(
        recorded_as=ALICE_ID, sender=ALICE_ID, run_ref="run-upstream-1", port=port, is_byok=True
    )
    upstream_gate = CreditGateState(
        run_ref="run-upstream-1", kind="run", port=port, lease=upstream_lease, tracker=team_tracker
    )
    assert upstream_gate.spend() == pytest.approx(250.0)  # upstream CreditLease stays platform_usd_total

    # Check Item 4 (R2) + Item 11 (R3): pure-personal idle _tick() never hits the DB; autospecced port
    lease._members.add(main_gate)
    spy_port = create_autospec(budget_port.LocalBudgetPort, instance=True)
    spy_port.acquire.side_effect = port.acquire
    lease.port = spy_port
    await lease._tick()
    assert spy_port.acquire.await_count == 0
    lease.port = port

    # Check Item 3 (R3): non-idle _tick() reuses upstream spacing (5.0s granted, 15.0s None)
    team_lease_tick = DaltonCreditLease(
        recorded_as=ALICE_ID,
        sender=ALICE_ID,
        run_ref="run-tick-spacing",
        port=create_autospec(budget_port.LocalBudgetPort, instance=True),
        credential_scope="team",
        enforce_team_cash=True,
    )
    team_lease_tick.port.acquire.return_value = LeaseVerdict(
        granted=True, ceiling_credits=1000.0, ttl_seconds=300.0, generation=1
    )
    import time as _time

    t_before = _time.monotonic()
    await team_lease_tick._tick()
    assert team_lease_tick._next_acquire_at - t_before >= _ACQUIRE_MIN_SPACING_SECONDS - 0.1
    team_lease_tick._next_acquire_at = 0.0
    team_lease_tick._lease_deadline = 0.0
    team_lease_tick.port.acquire.return_value = None
    t_before2 = _time.monotonic()
    await team_lease_tick._tick()
    assert team_lease_tick._next_acquire_at - t_before2 >= _ACQUIRE_RETRY_BACKOFF_SECONDS - 0.1

    # Check Item 10 (R3): concurrent / repeated leave() retires personal spend exactly once
    leave_lease = DaltonCreditLease(
        recorded_as=ALICE_ID,
        sender=ALICE_ID,
        run_ref="run-leave-once",
        port=create_autospec(budget_port.LocalBudgetPort, instance=True),
        credential_scope="personal",
        enforce_team_cash=True,
    )
    leave_lease.port.release.return_value = None
    m1 = CreditGateState(
        run_ref="m1", kind="task", port=leave_lease.port, lease=leave_lease, tracker=personal_tracker
    )
    m2 = CreditGateState(
        run_ref="m2", kind="run", port=leave_lease.port, lease=leave_lease, tracker=team_tracker
    )
    leave_lease._members.update({m1, m2})
    assert leave_lease.personal_api_spend_usd() == Decimal("0.35")
    await leave_lease.leave(m1)
    await leave_lease.leave(m1)  # second leave must NOT double-count
    assert leave_lease.personal_api_spend_usd() == Decimal("0.35")

    # Now test per-call checks via ModelResilienceMiddleware (Item 1: post-fallback enforcement)
    priced_personal_client = _make_autospec_llm_client(
        {
            "credential_scope": "personal",
            "billing_type": "byok",
            "pricing_model_id": "deepseek-flash",
            "pricing_provider": "deepseek",
        }
    )
    oauth_personal_client = _make_autospec_llm_client(
        {
            "credential_scope": "personal",
            "billing_type": "oauth",
            "pricing_model_id": "gpt-5.4",
            "pricing_provider": "codex-oauth",
        }
    )
    team_client = _make_autospec_llm_client(
        {
            "credential_scope": "team",
            "billing_type": "platform",
            "pricing_model_id": "deepseek-flash",
            "pricing_provider": "deepseek",
        }
    )

    called: list[str] = []

    async def _handler(req: ModelRequest) -> ModelResponse:
        called.append(str(req.model.metadata.get("credential_scope")) + ":" + str(req.model.metadata.get("billing_type")))
        return ModelResponse(result=[AIMessage(content="ok")])

    def _make_req(client: Any) -> ModelRequest:
        return ModelRequest(model=client, messages=[HumanMessage(content="hi")])

    mw = ModelResilienceMiddleware(primary_name="deepseek-flash", primary_client=priced_personal_client)

    # 1. Very first priced personal BYOK call (with cap == $0) -> DENIED!
    tok_task = current_credit_gate.set(child_gate)
    try:
        with pytest.raises(CreditStopError) as personal_err:
            await mw.awrap_model_call(_make_req(priced_personal_client), _handler)
    finally:
        current_credit_gate.reset(tok_task)
    assert "个人 API" in str(personal_err.value)
    assert lease.personal_api_denial is not None
    assert lease.personal_api_denial["type"] == "dalton_personal_api_budget"
    assert lease.denial is None  # Team denial NOT poisoned!

    # 2. Same lease (with live team lease): sibling TEAM call and PERSONAL OAUTH call STILL PROCEED!
    lease._lease_deadline = _time.monotonic() + 300.0
    tok_task = current_credit_gate.set(child_gate)
    try:
        await mw.awrap_model_call(_make_req(team_client), _handler)
        await mw.awrap_model_call(_make_req(oauth_personal_client), _handler)
    finally:
        current_credit_gate.reset(tok_task)
    assert called == ["team:platform", "personal:oauth"]

    # 3. Conversely, when TEAM denial is active on the lease:
    #    - Team call on subagent raises CreditStopError.
    #    - Personal OAuth on the SAME lease STILL PROCEEDS!
    lease._record(
        LeaseVerdict(
            granted=False,
            ceiling_credits=0.0,
            ttl_seconds=60.0,
            generation=2,
            quota={"type": "dalton_daily_budget", "message": "team cap hit"},
        )
    )
    lease.ceiling_credits = 0.0
    lease._members.add(child_gate)

    tok_task = current_credit_gate.set(child_gate)
    try:
        with pytest.raises(CreditStopError, match="team cap hit"):
            await mw.awrap_model_call(_make_req(team_client), _handler)
        await mw.awrap_model_call(_make_req(oauth_personal_client), _handler)
    finally:
        current_credit_gate.reset(tok_task)
    assert called[-1] == "personal:oauth"

    # 4. Main lane priced personal BYOK denial triggers interrupt via upstream build_pause_payload
    tok_main = current_credit_gate.set(main_gate)
    try:
        with pytest.raises((GraphInterrupt, RuntimeError)):
            await mw.awrap_model_call(_make_req(priced_personal_client), _handler)
    finally:
        current_credit_gate.reset(tok_main)


@pytest.mark.asyncio
async def test_ordinary_team_turn_does_not_sync_renew_before_model_call():
    """Item 1 & 4 (R3/R4): Ordinary team turns rely on the background refresher and do
    NOT call synchronous `ensure_covered` before a model call when no denial is recorded."""
    team_tracker = _make_autospec_tracker(platform_usd=0.25, cash_usd=1.50)
    team_client = _make_autospec_llm_client(
        {
            "credential_scope": "team",
            "billing_type": "platform",
            "pricing_model_id": "deepseek-flash",
            "pricing_provider": "deepseek",
        }
    )
    port = create_autospec(budget_port.LocalBudgetPort, instance=True)
    lease = DaltonCreditLease(
        recorded_as=ALICE_ID,
        sender=ALICE_ID,
        run_ref="run-ordinary-team",
        port=port,
        credential_scope="team",
        enforce_team_cash=True,
        ceiling_credits=100.0,
    )
    gate = CreditGateState(
        run_ref="run-ordinary-team",
        kind="run",
        port=port,
        lease=lease,
        tracker=team_tracker,  # 1500 credits >= 100 ceiling, but denial is None
    )
    lease._members.add(gate)
    mw = ModelResilienceMiddleware(primary_name="deepseek-flash", primary_client=team_client)

    called = 0

    async def _handler(_req: ModelRequest) -> ModelResponse:
        nonlocal called
        called += 1
        return ModelResponse(result=[AIMessage(content="ok")])

    tok = current_credit_gate.set(gate)
    try:
        await mw.awrap_model_call(
            ModelRequest(model=team_client, messages=[HumanMessage(content="hi")]),
            _handler,
        )
    finally:
        current_credit_gate.reset(tok)
    assert called == 1
    assert port.acquire.await_count == 0


@pytest.mark.asyncio
async def test_unattended_cash_fallback_lease_sync_renews_at_ceiling_and_stops_on_denial():
    """Item 1 (R4): Unattended cash fallback leases retain synchronous renewal at ceiling
    and raise `CreditStopError` immediately upon denial on both `CreditGateMiddleware.abefore_model`
    and `ModelResilienceMiddleware.awrap_model_call`."""
    team_tracker = _make_autospec_tracker(platform_usd=0.0, cash_usd=1.50)
    team_client = _make_autospec_llm_client(
        {
            "credential_scope": "team",
            "billing_type": "byok",
            "pricing_model_id": "deepseek-flash",
            "pricing_provider": "deepseek",
        }
    )

    # A. Direct ModelResilienceMiddleware path (e.g. retry or mid-turn fallback activation)
    port_res = create_autospec(budget_port.LocalBudgetPort, instance=True)
    port_res.acquire.return_value = LeaseVerdict(
        granted=False,
        ceiling_credits=100.0,
        ttl_seconds=60.0,
        generation=2,
        quota={"type": "dalton_unattended_cash_budget", "message": "unattended cap reached", "is_unattended_fallback": True},
    )
    lease_res = DaltonCreditLease(
        recorded_as=ALICE_ID,
        sender=ALICE_ID,
        run_ref="run-ucash-res",
        port=port_res,
        is_byok=True,
        is_unattended_fallback=True,
        credential_scope="team",
        enforce_team_cash=True,
        ceiling_credits=100.0,
    )
    gate_res = CreditGateState(
        run_ref="run-ucash-res",
        kind="run",
        port=port_res,
        lease=lease_res,
        tracker=team_tracker,  # 1500 credits >= 100 ceiling
    )
    lease_res._members.add(gate_res)
    mw_res = ModelResilienceMiddleware(primary_name="deepseek-flash", primary_client=team_client)
    handler_called = False

    async def _handler(_req: ModelRequest) -> ModelResponse:
        nonlocal handler_called
        handler_called = True
        return ModelResponse(result=[AIMessage(content="never")])

    tok_res = current_credit_gate.set(gate_res)
    try:
        with pytest.raises(CreditStopError, match="unattended cap reached"):
            await mw_res.awrap_model_call(
                ModelRequest(model=team_client, messages=[HumanMessage(content="go")]),
                _handler,
            )
    finally:
        current_credit_gate.reset(tok_res)
    assert port_res.acquire.await_count == 1
    assert handler_called is False

    # B. CreditGateMiddleware.abefore_model path (defers_stop_to_model_call is False for unattended fallback)
    port_bm = create_autospec(budget_port.LocalBudgetPort, instance=True)
    port_bm.account_refusal.return_value = None
    port_bm.acquire.return_value = LeaseVerdict(
        granted=False,
        ceiling_credits=100.0,
        ttl_seconds=60.0,
        generation=2,
        quota={"type": "dalton_unattended_cash_budget", "message": "unattended cap reached", "is_unattended_fallback": True},
    )
    lease_bm = DaltonCreditLease(
        recorded_as=ALICE_ID,
        sender=ALICE_ID,
        run_ref="run-ucash-bm",
        port=port_bm,
        is_byok=True,
        is_unattended_fallback=True,
        credential_scope="team",
        enforce_team_cash=True,
        ceiling_credits=100.0,
    )
    gate_bm = CreditGateState(
        run_ref="run-ucash-bm",
        kind="run",
        port=port_bm,
        lease=lease_bm,
        tracker=team_tracker,
    )
    lease_bm._members.add(gate_bm)
    tok_bm = current_credit_gate.set(gate_bm)
    try:
        with pytest.raises(CreditStopError, match="unattended cap reached"):
            await CreditGateMiddleware().abefore_model({}, None)
    finally:
        current_credit_gate.reset(tok_bm)
    assert port_bm.acquire.await_count == 1


@pytest.mark.asyncio
async def test_model_resilience_fallback_enforces_post_fallback_client_budget_gate(
    monkeypatch: pytest.MonkeyPatch,
):
    """Item 1 (R3): Budget enforcement inside ModelResilienceMiddleware inspects the
    post-fallback client on every attempt:
    - Personal BYOK primary fails -> falls back to Team BYOK candidate -> team cash gate blocks.
    - Team BYOK primary fails -> falls back to priced Personal BYOK candidate (cap $0) -> personal cap blocks.
    """
    personal_byok_client = _make_autospec_llm_client(
        {
            "credential_scope": "personal",
            "billing_type": "byok",
            "pricing_model_id": "deepseek-flash",
            "pricing_provider": "deepseek",
        }
    )
    team_byok_client = _make_autospec_llm_client(
        {
            "credential_scope": "team",
            "billing_type": "byok",
            "pricing_model_id": "deepseek-flash",
            "pricing_provider": "deepseek",
        }
    )

    # --- Case A: Personal BYOK primary fails (402) -> Team BYOK fallback blocked by team cash gate ---
    port_a = create_autospec(budget_port.LocalBudgetPort, instance=True)
    port_a.acquire.return_value = LeaseVerdict(
        granted=False,
        ceiling_credits=0.0,
        ttl_seconds=60.0,
        generation=1,
        quota={"type": "dalton_daily_budget", "message": "team daily cash exhausted"},
    )
    lease_a = DaltonCreditLease(
        recorded_as=ALICE_ID,
        sender=ALICE_ID,
        run_ref="run-fb-p2t",
        port=port_a,
        is_byok=True,
        credential_scope="personal",
        enforce_team_cash=True,
    )
    # Mark personal API check as already granted (e.g. unlimited cap) so primary runs
    lease_a._personal_cap_checked_once = True
    gate_a = CreditGateState(
        run_ref="run-fb-p2t",
        kind="task",
        port=port_a,
        lease=lease_a,
        tracker=_make_autospec_tracker(),
    )
    lease_a._members.add(gate_a)

    seen_clients_a: list[Any] = []

    class _Provider402Error(RuntimeError):
        status_code = 402

    async def _handler_a(req: ModelRequest) -> ModelResponse:
        seen_clients_a.append(req.model)
        raise _Provider402Error("personal key balance exhausted")

    mw_a = ModelResilienceMiddleware(
        primary_name="deepseek-flash",
        primary_client=personal_byok_client,
        fallbacks=[("deepseek-team-fb", team_byok_client)],
        max_retries=0,
    )
    tok_a = current_credit_gate.set(gate_a)
    try:
        with pytest.raises(CreditStopError, match="team daily cash exhausted"):
            await mw_a.awrap_model_call(
                ModelRequest(model=personal_byok_client, messages=[HumanMessage(content="go")]),
                _handler_a,
            )
    finally:
        current_credit_gate.reset(tok_a)
    # Primary ran and failed; fallback team client was blocked BEFORE handler ran!
    assert seen_clients_a == [personal_byok_client]

    # --- Case B: Team BYOK primary fails (402) -> Personal priced BYOK fallback (cap $0) blocked ---
    port_b = create_autospec(budget_port.LocalBudgetPort, instance=True)
    port_b.acquire.return_value = LeaseVerdict(
        granted=False,
        ceiling_credits=0.0,
        ttl_seconds=60.0,
        generation=1,
        quota={"type": "dalton_personal_api_budget", "message": "personal cap $0 reached"},
    )
    lease_b = DaltonCreditLease(
        recorded_as=ALICE_ID,
        sender=ALICE_ID,
        run_ref="run-fb-t2p",
        port=port_b,
        is_byok=True,
        credential_scope="team",
        enforce_team_cash=True,
        ceiling_credits=5000.0,
    )
    gate_b = CreditGateState(
        run_ref="run-fb-t2p",
        kind="task",
        port=port_b,
        lease=lease_b,
        tracker=_make_autospec_tracker(),
    )
    lease_b._members.add(gate_b)

    seen_clients_b: list[Any] = []

    async def _handler_b(req: ModelRequest) -> ModelResponse:
        seen_clients_b.append(req.model)
        raise _Provider402Error("team key balance exhausted")

    mw_b = ModelResilienceMiddleware(
        primary_name="deepseek-flash",
        primary_client=team_byok_client,
        fallbacks=[("deepseek-personal-fb", personal_byok_client)],
        max_retries=0,
    )
    tok_b = current_credit_gate.set(gate_b)
    try:
        with pytest.raises(CreditStopError, match="personal cap"):
            await mw_b.awrap_model_call(
                ModelRequest(model=team_byok_client, messages=[HumanMessage(content="go")]),
                _handler_b,
            )
    finally:
        current_credit_gate.reset(tok_b)
    # Team primary ran and failed; personal BYOK fallback was blocked BEFORE handler ran!
    assert seen_clients_b == [team_byok_client]
    assert lease_b.personal_api_denial is not None
    assert lease_b.denial is None


@pytest.mark.asyncio
async def test_personal_api_decimal_precision_ten_ten_cent_calls_block_eleventh(
    monkeypatch: pytest.MonkeyPatch,
):
    """Item 6 (R3): Ten $0.10 priced personal BYOK calls accumulate to exact Decimal('1.00')
    (not float 0.9999999999999999), so an $1.00 personal cap blocks the 11th call."""
    get_conn, _, _ = _make_autospec_db(fetchone_value={"personal_usage_usd": Decimal("0")})
    monkeypatch.setattr(budget_port, "get_db_connection", get_conn)
    monkeypatch.setattr(
        budget_port,
        "acquire_budget_advisory_lock",
        create_autospec(budget_port.acquire_budget_advisory_lock, side_effect=AsyncMock()),
    )
    monkeypatch.setattr(
        budget_port,
        "resolve_user_budget_config",
        create_autospec(
            budget_port.resolve_user_budget_config,
            side_effect=AsyncMock(
                return_value={
                    "daily_cap_usd": Decimal("10.00"),
                    "personal_api_daily_cap_usd": Decimal("1.00"),
                    "timezone": "Asia/Shanghai",
                    "notional_daily_cap_usd": None,
                    "default_task_cap_usd": None,
                    "unattended_cash_daily_cap_usd": Decimal("0"),
                    "configured": True,
                }
            ),
        ),
    )
    monkeypatch.setattr(
        budget_port,
        "fetch_personal_api_spend_today",
        create_autospec(
            budget_port.fetch_personal_api_spend_today,
            side_effect=AsyncMock(
                return_value={
                    "conversation_usd": Decimal("0"),
                    "journal_usd": Decimal("0"),
                    "total_usd": Decimal("0"),
                    "has_unpriced": False,
                }
            ),
        ),
    )
    monkeypatch.setattr(
        budget_port,
        "resolve_daily_limit_cooldown_locale",
        create_autospec(
            budget_port.resolve_daily_limit_cooldown_locale,
            side_effect=AsyncMock(return_value="zh-CN"),
        ),
    )

    from src.utils.tracking import per_call_token_tracker as tracker_mod

    # Patch calculate_cost_from_per_call_records so each record prices at exact $0.10 (float 0.1)
    monkeypatch.setattr(
        tracker_mod,
        "calculate_cost_from_per_call_records",
        create_autospec(
            tracker_mod.calculate_cost_from_per_call_records,
            side_effect=lambda records, _pricer=None: {
                "platform_cost": 0.0,
                "per_call_costs": [
                    {
                        "billing_type": "byok",
                        "credential_scope": "personal",
                        "cost": 0.1,
                    }
                    for _ in records
                ],
            },
        ),
    )

    tracker = PerCallTokenTracker()
    port = budget_port.LocalBudgetPort()
    lease = DaltonCreditLease(
        recorded_as=ALICE_ID,
        sender=ALICE_ID,
        run_ref="run-decimal-10x10c",
        port=port,
        is_byok=True,
        credential_scope="personal",
        enforce_team_cash=True,
    )
    gate = CreditGateState(
        run_ref="run-decimal-10x10c",
        kind="task",
        port=port,
        lease=lease,
        tracker=tracker,
    )
    lease._members.add(gate)
    personal_client = _make_autospec_llm_client(
        {
            "credential_scope": "personal",
            "billing_type": "byok",
            "pricing_model_id": "deepseek-flash",
            "pricing_provider": "deepseek",
        }
    )

    # 10 calls of $0.10 each must all be admitted (0.0 .. 0.90 < 1.00)
    for _ in range(10):
        await lease.enforce_before_model_call(gate, personal_client)
        rid = uuid4()
        tracker.on_chat_model_start(
            {},
            [],
            run_id=rid,
            metadata={
                "billing_type": "byok",
                "manifest_model": "deepseek-flash",
                "pricing_model_id": "deepseek-flash",
                "pricing_provider": "deepseek",
                "credential_scope": "personal",
            },
        )
        tracker.on_llm_end(_make_llm_result("deepseek-flash", 1000, 500), run_id=rid)

    assert tracker.personal_api_usd_total() == Decimal("1.0")
    assert lease.personal_api_spend_usd() == Decimal("1.0")

    # 11th call MUST be blocked because Decimal('1.0') >= Decimal('1.00')!
    with pytest.raises(CreditStopError) as exc_11:
        await lease.enforce_before_model_call(gate, personal_client)
    assert "个人 API" in str(exc_11.value)


@pytest.mark.asyncio
async def test_probe_llm_service_notifies_resolved_model_before_ainvoke(
    monkeypatch: pytest.MonkeyPatch,
):
    """Item 5 (R3): `_ProbeLLMService.complete` calls `notify_resolved_complete_model`
    before `self._client.ainvoke`, so a denied admission blocks before sending."""
    from src.dalton.services.provider_status import _ProbeLLMService

    events: list[str] = []
    client = _make_autospec_llm_client(
        {
            "pricing_model_id": "deepseek-flash",
            "pricing_provider": "deepseek",
            "billing_type": "byok",
            "credential_scope": "personal",
            "credential_owner_id": ALICE_ID,
        }
    )

    async def _fake_ainvoke(*_args: Any, **_kwargs: Any) -> AIMessage:
        events.append("ainvoke")
        return AIMessage(content="PONG", usage_metadata={"input_tokens": 5, "output_tokens": 2, "total_tokens": 7})

    client.ainvoke.side_effect = _fake_ainvoke

    orig_notify = complete_mod.notify_resolved_complete_model

    async def _spy_notify(model_name: str, llm_client: Any = None) -> None:
        events.append(f"notify:{model_name}")
        await orig_notify(model_name, llm_client)

    monkeypatch.setattr(
        complete_mod,
        "notify_resolved_complete_model",
        create_autospec(orig_notify, side_effect=_spy_notify),
    )

    svc = _ProbeLLMService(client)
    text, _usage = await svc.complete(
        request_model="deepseek-flash",
        user_prompt="ping",
        return_token_usage=True,
    )
    assert text == "PONG"
    assert events == ["notify:deepseek-flash", "ainvoke"]

    # Now verify end-to-end with dalton_complete: denied personal cap blocks BEFORE ainvoke!
    events.clear()
    monkeypatch.setattr(complete_mod, "notify_resolved_complete_model", orig_notify)
    from src.dalton import credentials as dalton_creds

    monkeypatch.setattr(
        dalton_creds,
        "get_team_credential_owner_id",
        create_autospec(dalton_creds.get_team_credential_owner_id, return_value=TEAM_OWNER_ID),
    )
    monkeypatch.setattr(
        complete_mod,
        "inspect_journal_state",
        create_autospec(
            complete_mod.inspect_journal_state,
            side_effect=AsyncMock(return_value=("proceed", None)),
        ),
    )
    monkeypatch.setattr(
        budget_gate,
        "check_personal_api_budget_admission",
        create_autospec(
            budget_gate.check_personal_api_budget_admission,
            side_effect=AsyncMock(return_value=(False, Decimal("0.50"), Decimal("0.50"), 900)),
        ),
    )
    monkeypatch.setattr(
        complete_mod,
        "resolve_daily_limit_cooldown_locale",
        create_autospec(
            complete_mod.resolve_daily_limit_cooldown_locale,
            side_effect=AsyncMock(return_value="zh-CN"),
        ),
    )
    with pytest.raises(HTTPException) as probe_429:
        await complete_mod.dalton_complete(
            llm_service=_ProbeLLMService(client),
            user_id=ALICE_ID,
            request_model="deepseek-flash",
            system_prompt="Reply with exactly: PONG",
            user_prompt="ping",
            purpose="provider_probe",
            raise_on_error=True,
        )
    assert probe_429.value.status_code == 429
    assert probe_429.value.detail["type"] == "dalton_personal_api_budget"
    assert events == []  # ainvoke was NEVER called!


@pytest.mark.asyncio
async def test_deferred_complete_claim_past_deadline_raises_before_upstream_send(
    monkeypatch: pytest.MonkeyPatch,
):
    """Item 3 (R5): When `defer_admission_to_client` is True and `claim_journal_invocation`
    completes after `deadline`, `_on_resolved_model` raises `DeadlineBeforeSendError` BEFORE
    the upstream model call is sent."""
    from src.dalton import credentials as dalton_creds

    clock_now = [1000.0]

    def _fake_monotonic() -> float:
        return clock_now[0]

    monkeypatch.setattr(
        complete_mod.time,
        "monotonic",
        create_autospec(complete_mod.time.monotonic, side_effect=_fake_monotonic),
    )
    monkeypatch.setattr(
        dalton_creds,
        "get_team_credential_owner_id",
        create_autospec(dalton_creds.get_team_credential_owner_id, return_value=TEAM_OWNER_ID),
    )
    monkeypatch.setattr(
        complete_mod,
        "inspect_journal_state",
        create_autospec(
            complete_mod.inspect_journal_state,
            side_effect=AsyncMock(return_value=("proceed", None)),
        ),
    )
    monkeypatch.setattr(
        complete_mod,
        "_check_cash_budget_admission",
        create_autospec(
            complete_mod._check_cash_budget_admission,
            side_effect=AsyncMock(return_value=(True, None, None, None)),
        ),
    )

    async def _slow_claim(**_kwargs: Any) -> tuple[str, dict[str, Any]]:
        # Claim finishes past the caller's deadline (1000.05 > 1000.04)
        clock_now[0] = 1000.05
        return ("claimed", {"attempt": 1})

    monkeypatch.setattr(
        complete_mod,
        "claim_journal_invocation",
        create_autospec(complete_mod.claim_journal_invocation, side_effect=_slow_claim),
    )
    monkeypatch.setattr(
        complete_mod,
        "complete_journal_failed",
        create_autospec(complete_mod.complete_journal_failed, side_effect=AsyncMock(return_value={})),
    )
    monkeypatch.setattr(
        complete_mod,
        "record_provider_event",
        create_autospec(complete_mod.record_provider_event, side_effect=AsyncMock()),
    )

    personal_llm = _make_autospec_llm_client(
        {
            "pricing_model_id": "deepseek-flash",
            "pricing_provider": "deepseek",
            "billing_type": "byok",
            "credential_scope": "personal",
            "credential_owner_id": ALICE_ID,
        }
    )
    upstream_sent = False

    async def _complete_with_notify(*_args: Any, **_kwargs: Any) -> tuple[str, dict[str, int]]:
        nonlocal upstream_sent
        await complete_mod.notify_resolved_complete_model("deepseek-flash", personal_llm)
        upstream_sent = True
        return "never-sent", {}

    res = await complete_mod.dalton_complete(
        _make_autospec_llm_service(_complete_with_notify),
        user_id=ALICE_ID,
        model="deepseek-flash",
        system_prompt="sys",
        user_prompt="deadline check",
        purpose="unit_test_deferred_deadline",
        deadline=1000.04,
        raise_on_error=False,
    )
    assert upstream_sent is False
    assert res.ok is False
    assert res.status == "failed"
    assert res.error_kind == "deadline"


# ---------------------------------------------------------------------------
# 7. Item 7: Personal API cap HTTP API requires interactive web session
# ---------------------------------------------------------------------------


def test_personal_api_cap_http_endpoints_require_web_session_and_allow_admin_read(
    monkeypatch: pytest.MonkeyPatch,
):
    """Item 7:
    - `PUT /api/v1/dalton/budget` with `personal_api_daily_cap_usd` rejects
      `X-Service-Token` callers with 403 `session_auth_required`.
    - Member's interactive web session writes own cap (number or null = unlimited).
    - Non-admin still gets 403 on `daily_cap_usd`.
    - Admin reads member's cap in `/members`, and `PUT /members/{id}/budget` rejects
      `personal_api_daily_cap_usd` (422).
    """
    from src.dalton import access_tiers, settings as dalton_settings

    saved_caps: dict[str, Any] = {}

    async def _fake_save_budget(user_id: str, **kwargs: Any) -> dict[str, Any]:
        saved_caps["user_id"] = user_id
        saved_caps.update(kwargs)
        val = kwargs.get("personal_api_daily_cap_usd")
        return {
            "daily_cap_usd": 10.0,
            "personal_api_daily_cap_usd": (
                None if val is None or val is budget_db._UNSET else float(val)
            ),
            "notional_daily_cap_usd": None,
            "configured": True,
        }

    monkeypatch.setattr(
        dalton_router_mod,
        "save_budget_settings",
        create_autospec(dalton_router_mod.save_budget_settings, side_effect=_fake_save_budget),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_auth_enabled",
        create_autospec(dalton_settings.is_dalton_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        access_tiers,
        "is_admin_user",
        create_autospec(access_tiers.is_admin_user, side_effect=AsyncMock(return_value=False)),
    )

    app = FastAPI()
    app.include_router(dalton_router_mod.router)
    app.dependency_overrides[get_current_user_id] = lambda: ALICE_ID
    client = TestClient(app)

    # 0. Service token trying to set personal_api_daily_cap_usd -> 403 session_auth_required!
    r_svc = client.put(
        "/api/v1/dalton/budget",
        headers={"X-Service-Token": "internal-svc-token"},
        json={"personal_api_daily_cap_usd": 12.5},
    )
    assert r_svc.status_code == 403
    assert r_svc.json()["detail"]["code"] == "session_auth_required"

    # 1. Member interactive web session sets own personal_api_daily_cap_usd -> 200 OK
    r1 = client.put("/api/v1/dalton/budget", json={"personal_api_daily_cap_usd": 12.5})
    assert r1.status_code == 200
    assert r1.json()["personal_api_daily_cap_usd"] == 12.5
    assert saved_caps["user_id"] == ALICE_ID
    assert saved_caps["personal_api_daily_cap_usd"] == 12.5

    # 2. Member clears own personal_api_daily_cap_usd (null = unlimited) -> 200 OK
    r2 = client.put("/api/v1/dalton/budget", json={"personal_api_daily_cap_usd": None})
    assert r2.status_code == 200
    assert r2.json()["personal_api_daily_cap_usd"] is None
    assert saved_caps["personal_api_daily_cap_usd"] is None

    # 3. Member cannot modify team daily_cap_usd -> 403 admin_required
    r3 = client.put("/api/v1/dalton/budget", json={"daily_cap_usd": 99.0})
    assert r3.status_code == 403
    assert r3.json()["detail"]["code"] == "admin_required"

    # 4. Admin reads member's personal_api_daily_cap_usd via GET /members
    row_formatted = members_db._format_member_role_row(
        {
            "user_id": ALICE_ID,
            "name": "Alice",
            "email": "alice@example.com",
            "tier": "internal",
            "granted_by": None,
            "updated_at": datetime.now(timezone.utc),
            "is_credential_holder": False,
            "daily_cap_usd": Decimal("10.00"),
            "notional_daily_cap_usd": None,
            "personal_api_daily_cap_usd": Decimal("12.50"),
        }
    )
    assert row_formatted["personal_api_daily_cap_usd"] == 12.5

    monkeypatch.setattr(
        members_db,
        "list_members_with_roles",
        create_autospec(
            members_db.list_members_with_roles,
            side_effect=AsyncMock(return_value=[row_formatted]),
        ),
    )
    monkeypatch.setattr(
        members_db,
        "list_member_personal_credentials_summary",
        create_autospec(
            members_db.list_member_personal_credentials_summary,
            side_effect=AsyncMock(return_value={}),
        ),
    )
    monkeypatch.setattr(
        budget_service,
        "enrich_member_notional_caps",
        create_autospec(
            budget_service.enrich_member_notional_caps,
            side_effect=AsyncMock(return_value=[row_formatted]),
        ),
    )
    from src.dalton.deployment_credentials.auth import require_deployment_admin_session

    app.dependency_overrides[require_deployment_admin_session] = lambda: "admin-1"
    r4 = client.get("/api/v1/dalton/members")
    assert r4.status_code == 200
    assert r4.json()["members"][0]["personal_api_daily_cap_usd"] == 12.5

    # 5. Admin cannot overwrite member's personal_api_daily_cap_usd via PUT /members/{id}/budget
    r5 = client.put(
        f"/api/v1/dalton/members/{ALICE_ID}/budget",
        json={"personal_api_daily_cap_usd": 5.0},
    )
    assert r5.status_code == 422
