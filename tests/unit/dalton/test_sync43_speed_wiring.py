"""Targeted tests for sync #43 speed wiring (eval items 1, 3, 4, and 6)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest


# ---------------------------------------------------------------------------
# Item 1 (eval 2.①): automation trigger passes speed and use="automation"
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("unattended", [False, True])
async def test_automation_turn_forwards_speed_and_use_to_resolve_llm_config(
    monkeypatch: pytest.MonkeyPatch, unattended: bool
) -> None:
    from src.dalton.services import automation_subscription_fallback as asf

    captured: list[dict] = []

    async def _fake_resolve(
        base_config,
        user_id,
        request_model,
        is_byok=None,
        slot="primary",
        reasoning_effort=None,
        speed=None,
        thread_id=None,
        *,
        use="chat",
        enabled_subagents=None,
        workspace_id=None,
        identity=None,
        user_facing=True,
        role="analyst",
        ignore_custom_models=False,
        preserve_antigravity_variant=False,
    ):
        captured.append(
            {
                "request_model": request_model,
                "speed": speed,
                "use": use,
                "reasoning_effort": reasoning_effort,
            }
        )
        return SimpleNamespace(llm=SimpleNamespace(name="gpt-6.1-terra"))

    resolve_spy = create_autospec(asf.resolve_llm_config, side_effect=_fake_resolve)
    monkeypatch.setattr(asf, "resolve_llm_config", resolve_spy)
    monkeypatch.setattr(asf, "is_automation_executor_turn", lambda _req, _meta: unattended)
    if unattended:
        from src.dalton.llm import unattended_fallback

        monkeypatch.setattr(unattended_fallback, "is_subscription_whitelist_active", lambda: False)
        monkeypatch.setattr(
            "src.dalton.settings.is_unattended_cash_fallback_enabled", lambda: False
        )
        monkeypatch.setattr(
            unattended_fallback,
            "resolve_eligible_channel_quota_fallback_platform",
            lambda *_a, **_kw: None,
        )

    request = SimpleNamespace(
        llm_model="gpt-6.1-terra",
        reasoning_effort="low",
        speed="flex",
        subagents_enabled=None,
        llm_model_system_only=False,
        origin=SimpleNamespace(type="automation"),
    )
    cfg, _meta = await asf.resolve_ptc_turn_llm_config(
        base_config=SimpleNamespace(),
        user_id="user-1",
        request=request,
        is_byok=True,
        thread_id="thread-1",
        workspace_id="ws-1",
        run_metadata={"automation_id": "auto-1"},
    )

    assert cfg is not None
    assert captured == [
        {
            "request_model": "gpt-6.1-terra",
            "speed": "flex",
            "use": "automation",
            "reasoning_effort": "low",
        }
    ]


# ---------------------------------------------------------------------------
# Item 3 (eval 2.③): channel fallback & OAuth rebuild use speed=
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_channel_fallback_builds_candidate_client_with_speed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness.config.agent import CredentialSource
    from src.dalton.llm.unattended_fallback import ChannelTurnQuotaFallbackController
    from src.server.services import account as account_mod
    from src.server.services.llm import clients as llm_clients
    from src.server.services.policy import Policy

    seen_speeds: list[str] = []
    fake_client = SimpleNamespace(metadata={"billing_type": "oauth"})

    async def _fake_resolve_model_client(
        user_id,
        model_name,
        *,
        is_byok,
        cache_key=None,
        reasoning_effort=None,
        speed="standard",
        allow_platform_fallback=False,
        policy=None,
        _pref_cache=None,
        _byok_cache=None,
        ignore_custom_models=False,
    ):
        seen_speeds.append(speed)
        return llm_clients.ResolvedClient(fake_client, "system", CredentialSource.OAUTH)

    monkeypatch.setattr(account_mod, "require_policy", create_autospec(account_mod.require_policy, return_value=Policy()))
    monkeypatch.setattr(
        llm_clients,
        "resolve_model_client",
        create_autospec(llm_clients.resolve_model_client, side_effect=_fake_resolve_model_client),
    )

    ctrl_fast = ChannelTurnQuotaFallbackController(
        user_id="user-1",
        platform="feishu",
        model_pref={"profiles": {"cand-fast": {"speed": "fast"}, "cand-std": {"speed": "standard"}}},
        speed="fast",
    )
    assert await ctrl_fast._build_candidate_client("cand-fast") is fake_client
    assert await ctrl_fast._build_candidate_client("cand-std") is fake_client
    assert seen_speeds == ["fast", "standard"]


@pytest.mark.asyncio
async def test_oauth_rebuild_forwards_speed_and_drops_when_client_slowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from langchain_openai import ChatOpenAI

    from src.dalton.llm import oauth_refresh
    from src.llms.client_copy import at_standard_speed, mark_speed
    from src.server.services.llm import clients as llm_clients

    seen: list[str] = []
    fresh = ChatOpenAI(model="m", api_key="fresh-k")
    oauth_refresh.tag_oauth_client(
        fresh,
        oauth_refresh.OAuthRebuildSpec(
            user_id="user-1",
            model_name="m",
            provider="codex-oauth",
            token_digest=oauth_refresh.token_digest("fresh-tok"),
            speed="fast",
        ),
    )

    async def _fake_resolve_oauth(
        user_id,
        model_name,
        reasoning_effort=None,
        speed="standard",
        cache_key=None,
        *,
        custom_entry=None,
    ):
        seen.append(speed)
        return fresh

    monkeypatch.setattr(
        llm_clients,
        "resolve_oauth_llm_client",
        create_autospec(llm_clients.resolve_oauth_llm_client, side_effect=_fake_resolve_oauth),
    )

    orig = ChatOpenAI(model="m", api_key="old-k", service_tier="priority")
    mark_speed(orig, "fast", {"service_tier": None})
    oauth_refresh.tag_oauth_client(
        orig,
        oauth_refresh.OAuthRebuildSpec(
            user_id="user-1",
            model_name="m",
            provider="codex-oauth",
            token_digest=oauth_refresh.token_digest("old-tok"),
            speed="fast",
        ),
    )

    rebuilt = await oauth_refresh.rebuild_oauth_client(orig)
    assert rebuilt is fresh
    slowed = at_standard_speed(orig)
    await oauth_refresh.rebuild_oauth_client(slowed)
    assert seen == ["fast", "standard"]


# ---------------------------------------------------------------------------
# Item 4 (eval 2.④): build_byok_client_for_dalton preserves speed="fast"
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_build_byok_client_for_dalton_sets_fast_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton import personal_credentials as pc
    from src.llms.client_copy import client_speed
    from src.server.services.llm import clients as llm_clients
    from src.server.services.llm.user_models import ModelSource

    async def _no_egress(*_a, **_kw):
        return {}

    async def _fake_policy(**_kw):
        return pc.ByokClientPolicyContext(
            scope="personal",
            owner_user_id="user-1",
            client_kwargs={},
        )

    monkeypatch.setattr(pc, "prepare_byok_client_policy", _fake_policy)
    monkeypatch.setattr(llm_clients, "_egress_kwargs", _no_egress)

    route = SimpleNamespace(
        custom_config=None,
        provider="openai",
        base_url=None,
        holding="user-1",
        key={"api_key": "sk-test-key"},
    )
    entry = {"provider": "openai", "fast": {"service_tier": "priority"}}
    client = await pc.build_byok_client_for_dalton(
        user_id="user-1",
        model_name="gpt-6.1-terra",
        source=ModelSource.SYSTEM,
        config_entry=entry,
        route=route,
        mc=SimpleNamespace(),
        speed="fast",
    )

    assert client is not None
    assert client_speed(client) == "fast"
    assert client.metadata["speed"] == "fast"
    assert client.metadata["credential_scope"] == "personal"


# ---------------------------------------------------------------------------
# Item 6 (eval 3.1): call record carries credential_scope + speed (2x price)
# ---------------------------------------------------------------------------


def test_call_record_carries_credential_scope_and_speed_and_prices_fast_2x(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.llms import pricing_utils
    from src.utils.tracking.core import PricingResolver, calculate_cost_from_per_call_records
    from src.utils.tracking.per_call_token_tracker import (
        billing_attribution,
        build_call_record,
    )

    def _record(speed: str | None):
        meta = {
            "billing_type": "byok",
            "manifest_model": "gpt-6.1-terra",
            "pricing_model_id": "gpt-6.1-terra",
            "pricing_provider": "openai",
            "credential_scope": "personal",
        }
        if speed is not None:
            meta["speed"] = speed
        msg = SimpleNamespace(
            usage_metadata={"input_tokens": 1_000_000, "output_tokens": 500_000},
            response_metadata={"model_name": "gpt-6.1-terra"},
        )
        attr = billing_attribution(meta, run_id="run-1")
        return build_call_record(
            msg,
            None,
            attr,
            run_id="run-1",
            parent_run_id=None,
            timestamp="2026-12-30T00:00:00+00:00",
        )

    fast_rec = _record("fast")
    std_rec = _record(None)
    assert fast_rec is not None and std_rec is not None
    assert fast_rec["credential_scope"] == "personal"
    assert fast_rec["speed"] == "fast"
    assert std_rec["credential_scope"] == "personal"
    assert std_rec["speed"] is None

    card = {
        "input": 2.0,
        "output": 8.0,
        "unit": "per_1m_tokens",
        "speed_rates": {"fast": 2, "flex": 0.5},
    }
    monkeypatch.setattr(pricing_utils, "find_model_pricing", lambda *_a, **_kw: card)
    resolver = PricingResolver()
    fast_cost = calculate_cost_from_per_call_records([fast_rec], resolve=resolver)["total_cost"]
    std_cost = calculate_cost_from_per_call_records([std_rec], resolve=resolver)["total_cost"]
    assert std_cost == pytest.approx(6.0)
    assert fast_cost == pytest.approx(12.0)
    assert fast_cost == pytest.approx(2.0 * std_cost)


# ---------------------------------------------------------------------------
# Sync #43 r1 fixes (items 1, 2, 5, 9)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_channel_fallback_slowed_candidate_retries_at_standard_and_stays_unbenched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 1: a Flex/Fast fallback candidate that hits a long-horizon 429 leaves
    its speed instead of getting benched, retries at standard, emits the notice,
    and subsequent steps start directly at standard."""
    from contextlib import nullcontext
    from unittest.mock import AsyncMock

    from langchain_openai import ChatOpenAI

    from harness.agent.middleware.model_resilience import (
        ModelResilienceMiddleware,
        _AttemptRecord,
    )
    from src.dalton.llm import model_resilience_dalton as mrd
    from src.llms.client_copy import client_speed, mark_speed
    from src.llms.provider_errors import ProviderRefusal

    class _RateLimit429(Exception):
        status_code = 429

        def __init__(self) -> None:
            super().__init__("rate limit exceeded for fast tier")
            self.provider_refusal = ProviderRefusal("rate_limited")
            self.response = SimpleNamespace(
                status_code=429,
                headers={"retry-after": "3600"},
            )

    fast_client = ChatOpenAI(model="gpt-6.1-terra-fast", api_key="k")
    mark_speed(fast_client, "fast", {"model": "gpt-6.1-terra"})

    primary_client = ChatOpenAI(model="claude-sonnet-4-6", api_key="k")
    mw = ModelResilienceMiddleware(
        primary_name="claude-sonnet-4-6",
        primary_client=primary_client,
        fallbacks=[("gpt-6.1-terra", fast_client)],
    )
    mw._aremember_quota_exhausted = AsyncMock()
    notices: list[dict] = []
    monkeypatch.setattr(
        mw,
        "_emit_fallback",
        lambda rec, from_m, to_client, req, **kw: notices.append(
            {
                "from": from_m,
                "from_speed": kw.get("from_speed"),
                "to_speed": client_speed(to_client),
            }
        ),
    )

    seen_speeds: list[str] = []

    async def _handler(req):
        spd = client_speed(req.model)
        seen_speeds.append(spd)
        if spd == "fast":
            raise _RateLimit429()
        return SimpleNamespace(result=[SimpleNamespace(content="ok", tool_calls=[])])

    class _FakeReq:
        def __init__(self, model) -> None:
            self.model = model
            self.messages: list = []
            self.model_settings: dict = {}
            self.system_message = None
            self.tools: list = []
            self.state: dict = {}

        def override(self, **kw):
            return _FakeReq(kw.get("model", self.model))

    req = _FakeReq(primary_client)

    # First call: fast hits 429 with 3600s retry-after -> NOT benched, retries standard, emits notice.
    ans1, err1 = await mrd.acall_single_candidate(
        mw,
        request=req,
        handler=_handler,
        name="gpt-6.1-terra",
        client=fast_client,
        index=1,
        answering_ctx=lambda *_a: nullcontext(),
        refuse_unfinished=lambda _r: None,
        stripped_ids=lambda *_a: [],
        attempt_record_cls=_AttemptRecord,
    )
    assert err1 is None and ans1 is not None
    assert seen_speeds == ["fast", "standard"]
    mw._aremember_quota_exhausted.assert_not_awaited()
    assert notices == [
        {"from": "gpt-6.1-terra", "from_speed": "fast", "to_speed": "standard"}
    ]

    # Second step with original fast candidate client -> starts straight at standard.
    seen_speeds.clear()
    ans2, err2 = await mrd.acall_single_candidate(
        mw,
        request=req,
        handler=_handler,
        name="gpt-6.1-terra",
        client=fast_client,
        index=1,
        answering_ctx=lambda *_a: nullcontext(),
        refuse_unfinished=lambda _r: None,
        stripped_ids=lambda *_a: [],
        attempt_record_cls=_AttemptRecord,
    )
    assert err2 is None and ans2 is not None
    assert seen_speeds == ["standard"]


@pytest.mark.asyncio
async def test_channel_controller_inherits_resolved_run_speed_when_request_omits_speed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 2: when request.speed is None and account/thread resolved to flex,
    ChannelTurnQuotaFallbackController receives run_speed='flex'."""
    from src.dalton.services import automation_subscription_fallback as asf
    from src.dalton.services import automation_thread_model as atm

    # (a) resolve_automation_turn_llm_config
    async def _fake_resolve(*_a, **_kw):
        return SimpleNamespace(
            llm=SimpleNamespace(name="gpt-6.1-terra"),
            llm_client=SimpleNamespace(metadata={}),
            credential_source="oauth",
            run_speed="flex",
        )

    monkeypatch.setattr(asf, "resolve_llm_config", _fake_resolve)
    monkeypatch.setattr(
        asf.user_models,
        "get_model_preference",
        create_autospec(asf.user_models.get_model_preference, return_value={}),
    )
    cfg_a, _ = await asf.resolve_automation_turn_llm_config(
        SimpleNamespace(),
        "user-1",
        "gpt-6.1-terra",
        True,
        speed=None,
        channel_platform="feishu",
    )
    assert getattr(cfg_a, "_dalton_channel_quota_fallback").speed == "flex"

    # (b) resolve_turn_config_with_automation_inheritance (user_models already patched above)
    from src.dalton.llm import unattended_fallback as uf

    monkeypatch.setattr(
        uf,
        "resolve_eligible_channel_quota_fallback_platform",
        lambda *_a, **_kw: "feishu",
    )
    req = SimpleNamespace(
        llm_model="gpt-6.1-terra",
        reasoning_effort=None,
        speed=None,
        platform="feishu",
        origin=SimpleNamespace(type="channel"),
    )
    cfg_b = await atm.resolve_turn_config_with_automation_inheritance(
        user_id="user-1",
        thread_id="t-1",
        request=req,
        requested_model="gpt-6.1-terra",
        held_model=None,
        from_service=False,
        resolve=_fake_resolve,
    )
    assert getattr(cfg_b, "_dalton_channel_quota_fallback").speed == "flex"


@pytest.mark.asyncio
async def test_resolve_ptc_turn_llm_config_uses_wakeup_for_wake_query_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 9: resolve_ptc_turn_llm_config passes use='wakeup' for WAKE_QUERY_TYPES."""
    from src.dalton.llm import unattended_fallback
    from src.dalton.services import automation_subscription_fallback as asf

    resolve = create_autospec(
        asf.resolve_llm_config,
        return_value=SimpleNamespace(llm=SimpleNamespace(name="gpt-6.1-terra")),
    )
    monkeypatch.setattr(asf, "resolve_llm_config", resolve)
    monkeypatch.setattr(asf, "is_automation_executor_turn", lambda _r, _m: False)
    monkeypatch.setattr(unattended_fallback, "is_subscription_whitelist_active", lambda: False)
    monkeypatch.setattr("src.dalton.settings.is_unattended_cash_fallback_enabled", lambda: False)
    monkeypatch.setattr(
        unattended_fallback,
        "resolve_eligible_channel_quota_fallback_platform",
        lambda *_a, **_kw: None,
    )

    for qtype in ("wakeup", "market_target"):
        req = SimpleNamespace(
            llm_model="gpt-6.1-terra",
            reasoning_effort=None,
            speed=None,
            subagents_enabled=None,
            llm_model_system_only=False,
            query_type=qtype,
            origin=None,
        )
        await asf.resolve_ptc_turn_llm_config(
            base_config=SimpleNamespace(),
            user_id="user-1",
            request=req,
            thread_id="t-1",
            workspace_id="w-1",
        )
    assert [c.kwargs["use"] for c in resolve.await_args_list] == ["wakeup", "wakeup"]


@pytest.mark.asyncio
async def test_dalton_complete_extends_outer_timeout_only_for_flex_without_explicit_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 5: when timeout is omitted and resolved client runs at Flex, the outer
    timeout leaves room for one standard-speed retry; standard calls keep the original limit."""
    import asyncio

    from langchain_openai import ChatOpenAI

    from src.dalton.llm import complete as complete_mod
    from src.llms.api_call import ask_at_its_speed
    from src.llms.client_copy import client_speed, mark_speed

    attempts: list[str] = []

    class _FakeLLMService:
        def __init__(self, client) -> None:
            self._client = client

        async def complete(self, *, timeout=None, waited_on=False, **_kw):
            await complete_mod.notify_resolved_complete_model("gpt-6.1-terra", self._client)

            async def _ask(c):
                spd = client_speed(c)
                attempts.append(spd)
                if spd == "flex" or self._client is std_client:
                    await asyncio.sleep(0.25)
                return ("ok", {"input_tokens": 1, "output_tokens": 1})

            return await ask_at_its_speed(self._client, _ask, timeout=timeout)

    flex_client = ChatOpenAI(model="gpt-6.1-terra", api_key="k", service_tier="flex")
    mark_speed(flex_client, "flex", {"service_tier": None})
    std_client = ChatOpenAI(model="gpt-6.1-terra", api_key="k")

    # Flex timeout triggers standard retry and succeeds past the single-try timeout.
    res_flex = await complete_mod.dalton_complete(
        llm_service=_FakeLLMService(flex_client),
        user_id="u-1",
        user_prompt="hi",
        request_model="gpt-6.1-terra",
        timeout_s=0.12,
        skip_journal=True,
        waited_on=False,
    )
    assert res_flex.ok is True
    assert attempts == ["flex", "standard"]

    # Standard client still times out at the single-try outer timeout.
    attempts.clear()
    res_std = await complete_mod.dalton_complete(
        llm_service=_FakeLLMService(std_client),
        user_id="u-1",
        user_prompt="hi",
        request_model="gpt-6.1-terra",
        timeout_s=0.12,
        skip_journal=True,
        waited_on=False,
    )
    assert res_std.ok is False
    assert attempts == ["standard"]
