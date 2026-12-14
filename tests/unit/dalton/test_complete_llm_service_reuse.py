"""Tests for process-level `LLMService` / standalone config reuse in `dalton_complete` and `assist_json`."""

from __future__ import annotations

from typing import Any
from unittest.mock import create_autospec

import pytest

from harness import config as harness_config_mod
from harness.config.agent import AgentConfig, LLMConfig
from src.dalton.llm import assist as assist_mod
from src.dalton.llm import complete as complete_mod
from src.server import runtime as server_runtime
from src.server.services.llm import service as llm_svc_mod


def _stub_pricing_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub DB-free pricing identity so `dalton_complete(..., skip_journal=True)` runs hermetically."""
    monkeypatch.setattr(
        complete_mod,
        "_resolve_model_pricing_identity",
        create_autospec(
            complete_mod._resolve_model_pricing_identity,
            instance=False,
            return_value=("platform", "openai", "gpt-4o-mini", "openai"),
        ),
    )
    monkeypatch.setattr(
        complete_mod,
        "model_requires_user_oauth",
        create_autospec(
            complete_mod.model_requires_user_oauth,
            instance=False,
            return_value=False,
        ),
    )


def _fake_agent_config() -> Any:
    cfg = create_autospec(AgentConfig, instance=True)
    cfg.llm = LLMConfig(name="gpt-4o-mini", background="gpt-4o-mini")
    return cfg


@pytest.mark.asyncio
async def test_injected_llm_service_never_calls_load_from_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_pricing_and_env(monkeypatch)
    load_spy = create_autospec(
        harness_config_mod.load_from_files,
        instance=False,
        return_value=_fake_agent_config(),
    )
    monkeypatch.setattr(harness_config_mod, "load_from_files", load_spy)

    runtime_svc = create_autospec(llm_svc_mod.LLMService, instance=True)
    injected_svc = create_autospec(llm_svc_mod.LLMService, instance=True)
    injected_svc.complete.return_value = ("injected-ok", {"input_tokens": 5, "output_tokens": 2})
    monkeypatch.setattr(server_runtime, "llm_service", runtime_svc)

    res = await complete_mod.dalton_complete(
        llm_service=injected_svc,
        user_id="user-1",
        user_prompt="ping",
        purpose="test.injected",
        request_model="gpt-4o-mini",
        skip_journal=True,
    )

    assert res.ok is True
    assert res.text == "injected-ok"
    assert load_spy.call_count == 0
    assert injected_svc.complete.call_count == 1
    assert runtime_svc.complete.call_count == 0


@pytest.mark.asyncio
async def test_runtime_llm_service_reused_without_loading_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_pricing_and_env(monkeypatch)
    load_spy = create_autospec(
        harness_config_mod.load_from_files,
        instance=False,
        return_value=_fake_agent_config(),
    )
    monkeypatch.setattr(harness_config_mod, "load_from_files", load_spy)

    runtime_svc = create_autospec(llm_svc_mod.LLMService, instance=True)
    runtime_svc.complete.side_effect = [
        ("first-ok", {"input_tokens": 10, "output_tokens": 3}),
        ("second-ok", {"input_tokens": 12, "output_tokens": 4}),
    ]
    monkeypatch.setattr(server_runtime, "llm_service", runtime_svc)

    r1 = await complete_mod.dalton_complete(
        user_id="user-1",
        user_prompt="first",
        purpose="test.runtime_reuse",
        request_model="gpt-4o-mini",
        skip_journal=True,
    )
    r2 = await complete_mod.dalton_complete(
        user_id="user-1",
        user_prompt="second",
        purpose="test.runtime_reuse",
        request_model="gpt-4o-mini",
        skip_journal=True,
    )

    assert r1.ok is True and r1.text == "first-ok"
    assert r2.ok is True and r2.text == "second-ok"
    assert runtime_svc.complete.call_count == 2
    assert load_spy.call_count == 0


@pytest.mark.asyncio
async def test_runtime_agent_config_reused_without_loading_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_pricing_and_env(monkeypatch)
    load_spy = create_autospec(
        harness_config_mod.load_from_files,
        instance=False,
        return_value=_fake_agent_config(),
    )
    monkeypatch.setattr(harness_config_mod, "load_from_files", load_spy)

    runtime_cfg = _fake_agent_config()
    monkeypatch.setattr(server_runtime, "llm_service", None)
    monkeypatch.setattr(server_runtime, "agent_config", runtime_cfg)

    fake_svc = create_autospec(llm_svc_mod.LLMService, instance=True)
    fake_svc.complete.return_value = ("cfg-ok", {"input_tokens": 4, "output_tokens": 2})
    svc_ctor = create_autospec(llm_svc_mod.LLMService, instance=False, return_value=fake_svc)
    monkeypatch.setattr(llm_svc_mod, "LLMService", svc_ctor)

    r1 = await complete_mod.dalton_complete(
        user_id="user-1",
        user_prompt="one",
        purpose="test.runtime_cfg",
        request_model="gpt-4o-mini",
        skip_journal=True,
    )
    r2 = await complete_mod.dalton_complete(
        user_id="user-1",
        user_prompt="two",
        purpose="test.runtime_cfg",
        request_model="gpt-4o-mini",
        skip_journal=True,
    )

    assert r1.ok is True and r2.ok is True
    assert load_spy.call_count == 0
    assert svc_ctor.call_count == 2
    assert all(call.kwargs["agent_config"] is runtime_cfg for call in svc_ctor.call_args_list)


@pytest.mark.asyncio
async def test_standalone_consecutive_complete_calls_load_config_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_pricing_and_env(monkeypatch)
    monkeypatch.setattr(server_runtime, "llm_service", None)
    monkeypatch.setattr(server_runtime, "agent_config", None)

    loaded_cfg = _fake_agent_config()
    load_spy = create_autospec(
        harness_config_mod.load_from_files,
        instance=False,
        return_value=loaded_cfg,
    )
    monkeypatch.setattr(harness_config_mod, "load_from_files", load_spy)

    fake_svc = create_autospec(llm_svc_mod.LLMService, instance=True)
    fake_svc.complete.side_effect = [
        ("call-1", {"input_tokens": 8, "output_tokens": 2}),
        ("call-2", {"input_tokens": 9, "output_tokens": 3}),
    ]
    svc_ctor = create_autospec(llm_svc_mod.LLMService, instance=False, return_value=fake_svc)
    monkeypatch.setattr(llm_svc_mod, "LLMService", svc_ctor)

    r1 = await complete_mod.dalton_complete(
        user_id="user-1",
        user_prompt="first standalone",
        purpose="test.standalone_seq",
        request_model="gpt-4o-mini",
        skip_journal=True,
    )
    r2 = await complete_mod.dalton_complete(
        user_id="user-1",
        user_prompt="second standalone",
        purpose="test.standalone_seq",
        request_model="gpt-4o-mini",
        skip_journal=True,
    )

    assert r1.ok is True and r1.text == "call-1"
    assert r2.ok is True and r2.text == "call-2"
    assert load_spy.call_count == 1
    assert fake_svc.complete.call_count == 2


@pytest.mark.asyncio
async def test_standalone_consecutive_assist_json_calls_load_config_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_pricing_and_env(monkeypatch)
    monkeypatch.setattr(server_runtime, "llm_service", None)
    monkeypatch.setattr(server_runtime, "agent_config", None)

    loaded_cfg = _fake_agent_config()
    load_spy = create_autospec(
        harness_config_mod.load_from_files,
        instance=False,
        return_value=loaded_cfg,
    )
    monkeypatch.setattr(harness_config_mod, "load_from_files", load_spy)

    fake_svc = create_autospec(llm_svc_mod.LLMService, instance=True)
    fake_svc.complete.side_effect = [
        ('{"ok": true}', {"input_tokens": 10, "output_tokens": 5}),
        ('{"ok": false}', {"input_tokens": 11, "output_tokens": 5}),
    ]
    svc_ctor = create_autospec(llm_svc_mod.LLMService, instance=False, return_value=fake_svc)
    monkeypatch.setattr(llm_svc_mod, "LLMService", svc_ctor)

    schema = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
        "additionalProperties": False,
    }
    res1 = await assist_mod.assist_json(
        task="t1",
        instructions="Return JSON.",
        payload={"n": 1},
        schema=schema,
        user_id="user-1",
        model="gpt-4o-mini",
        skip_journal=True,
    )
    res2 = await assist_mod.assist_json(
        task="t2",
        instructions="Return JSON.",
        payload={"n": 2},
        schema=schema,
        user_id="user-1",
        model="gpt-4o-mini",
        skip_journal=True,
    )

    assert res1.ok is True and res1.data == {"ok": True}
    assert res2.ok is True and res2.data == {"ok": False}
    assert load_spy.call_count == 1


@pytest.mark.asyncio
async def test_standalone_failed_load_is_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_pricing_and_env(monkeypatch)
    monkeypatch.setattr(server_runtime, "llm_service", None)
    monkeypatch.setattr(server_runtime, "agent_config", None)

    loaded_cfg = _fake_agent_config()
    load_spy = create_autospec(
        harness_config_mod.load_from_files,
        instance=False,
        side_effect=[RuntimeError("transient config error"), loaded_cfg],
    )
    monkeypatch.setattr(harness_config_mod, "load_from_files", load_spy)

    fake_svc = create_autospec(llm_svc_mod.LLMService, instance=True)
    fake_svc.complete.return_value = ("recovered", {"input_tokens": 5, "output_tokens": 2})
    svc_ctor = create_autospec(llm_svc_mod.LLMService, instance=False, return_value=fake_svc)
    monkeypatch.setattr(llm_svc_mod, "LLMService", svc_ctor)

    r1 = await complete_mod.dalton_complete(
        user_id="user-1",
        user_prompt="fail first",
        purpose="test.retry_load",
        request_model="gpt-4o-mini",
        skip_journal=True,
    )
    r2 = await complete_mod.dalton_complete(
        user_id="user-1",
        user_prompt="succeed second",
        purpose="test.retry_load",
        request_model="gpt-4o-mini",
        skip_journal=True,
    )

    assert r1.ok is False
    assert r2.ok is True and r2.text == "recovered"
    assert load_spy.call_count == 2
