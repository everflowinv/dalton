"""Whose money a next-message suggestion may spend, and when it stops."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest
from fastapi import HTTPException

from harness.config.agent import CredentialSource, PromptSuggestionConfig
from src.dalton import credentials
from src.dalton.budget import gate as budget_gate
from src.server.dependencies import usage_limits
from src.server.handlers import prompt_suggestion as handler
from src.server.services import thread_agent
from src.server.services.llm import thread_model
from src.server.services.prompt_suggestion.context import context_for


def _config(scope: str, *, chosen=None):
    settings = PromptSuggestionConfig()
    settings.context = chosen
    return SimpleNamespace(
        feature_enabled=lambda key: key == "prompt_suggestions",
        prompt_suggestions=settings,
        credential_payer=SimpleNamespace(payer="own_key"),
        credential_source=CredentialSource.BYOK,
        llm=SimpleNamespace(name="claude-sonnet-5"),
        llm_client=SimpleNamespace(metadata={"credential_scope": scope, "billing_type": "byok"}),
    )


def _sharing(monkeypatch: pytest.MonkeyPatch, on: bool) -> None:
    monkeypatch.setattr(
        credentials, "is_team_credential_sharing_enabled",
        create_autospec(credentials.is_team_credential_sharing_enabled, return_value=on),
    )


def test_automatic_reads_the_whole_thread_only_on_the_persons_own_credential(monkeypatch: pytest.MonkeyPatch):
    _sharing(monkeypatch, True)
    assert context_for(_config("personal")) == "auto_thread"
    assert context_for(_config("team")) == "digest"
    assert context_for(_config("team", chosen="thread")) == "thread"


def test_a_single_user_installs_own_key_is_the_persons(monkeypatch: pytest.MonkeyPatch):
    _sharing(monkeypatch, False)
    assert context_for(_config("team")) == "auto_thread"


@pytest.mark.asyncio
async def test_whole_thread_call_stops_at_the_daily_budget(monkeypatch: pytest.MonkeyPatch):
    seen = []

    async def _spent(user_id, *, byok=False, surface=None):
        seen.append((user_id, byok, budget_gate.current_credential_admission_info().credential_scope))
        raise HTTPException(status_code=429)

    monkeypatch.setattr(
        thread_agent, "thread_route",
        create_autospec(thread_agent.thread_route, return_value=({"llm_model": "claude-sonnet-5"}, None)),
    )
    monkeypatch.setattr(handler, "_resolver", create_autospec(handler._resolver, return_value=None))
    monkeypatch.setattr(
        thread_model, "resolve_turn_config",
        create_autospec(thread_model.resolve_turn_config, return_value=_config("team")),
    )
    monkeypatch.setattr(
        usage_limits, "enforce_credit_limit",
        create_autospec(usage_limits.enforce_credit_limit, side_effect=_spent),
    )
    build = create_autospec(handler._thread_agent)
    monkeypatch.setattr(handler, "_thread_agent", build)

    with pytest.raises(HTTPException):
        await handler._from_thread("t-1", "u-1", "own_key")

    assert seen == [("u-1", True, "team")]
    build.assert_not_called()
