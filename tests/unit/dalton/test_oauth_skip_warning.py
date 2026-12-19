"""Disconnected OAuth candidates in fallback/role chains log a one-line WARNING without stack trace."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest
from fastapi import HTTPException

from harness.config.agent import CredentialSource
from src.server.services.llm import clients
from src.server.services.llm.clients import LLMRole, ResolvedClient
from src.server.services.llm.user_models import ModelSource
from src.server.services.policy import ALLOW_ALL


def _oauth_required_error(model_name: str, provider: str = "sample-oauth") -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={
            "message": f"Model '{model_name}' requires a connected {provider} account.",
            "type": "oauth_required",
            "link": {"url": "/setup/method", "label": "Connect account"},
        },
    )


@pytest.mark.asyncio
async def test_disconnected_oauth_fallback_logs_warning_without_traceback(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def _resolve(user_id, model_name, **kwargs):
        if model_name == "disconnected-oauth":
            raise _oauth_required_error(model_name)
        return ResolvedClient(
            SimpleNamespace(model=model_name),
            ModelSource.SYSTEM,
            CredentialSource.OAUTH,
        )

    monkeypatch.setattr(
        clients,
        "resolve_model_client",
        create_autospec(clients.resolve_model_client, side_effect=_resolve),
    )
    monkeypatch.setattr(clients, "_stamp", create_autospec(clients._stamp, return_value=None))

    config = SimpleNamespace(
        credential_source=CredentialSource.OAUTH,
        prompt_guidance=None,
        llm=SimpleNamespace(fallback=["disconnected-oauth", "healthy-oauth"]),
    )

    with caplog.at_level(logging.WARNING, logger="src.server.handlers.chat_handler"):
        await clients._resolve_fallback_clients(
            config,
            "user-1",
            {},
            {},
            is_byok=True,
            cache_key="t-1",
            policy=ALLOW_ALL,
        )

    assert config.fallback_llm_names == ["healthy-oauth"]
    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert error_records == []
    warn_records = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "disconnected-oauth" in r.getMessage()
    ]
    assert len(warn_records) == 1
    assert warn_records[0].exc_info is None
    assert "oauth_required" in warn_records[0].getMessage()


@pytest.mark.asyncio
async def test_disconnected_oauth_role_logs_warning_without_traceback_and_unexpected_stays_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def _resolve(user_id, model_name, **kwargs):
        if model_name == "disconnected-role-oauth":
            raise _oauth_required_error(model_name)
        raise RuntimeError("unexpected resolver crash")

    monkeypatch.setattr(
        clients,
        "resolve_model_client",
        create_autospec(clients.resolve_model_client, side_effect=_resolve),
    )
    monkeypatch.setattr(clients, "_stamp", create_autospec(clients._stamp, return_value=None))
    monkeypatch.setattr(
        clients.user_models,
        "guidance_for",
        create_autospec(clients.user_models.guidance_for, return_value="guidance"),
    )

    config = SimpleNamespace(
        credential_source=CredentialSource.PLATFORM,
        llm_client=None,
        prompt_guidance="guidance",
        subsidiary_llm_clients={},
        role_prompt_guidance={},
        role_base_client=lambda: None,
    )

    with caplog.at_level(logging.WARNING, logger="src.server.handlers.chat_handler"):
        await clients._resolve_role_clients(
            config,
            "user-1",
            [
                LLMRole("subagent:parallel-a", "disconnected-role-oauth", own_client=True),
                LLMRole("subagent:parallel-b", "broken-model", own_client=True),
            ],
            {},
            {},
            is_byok=True,
            cache_key="t-1",
            policy=ALLOW_ALL,
            main_model="main-model",
        )

    oauth_warns = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "disconnected-role-oauth" in r.getMessage()
    ]
    assert len(oauth_warns) == 1
    assert oauth_warns[0].exc_info is None
    assert "oauth_required" in oauth_warns[0].getMessage()

    oauth_errors = [
        r for r in caplog.records
        if r.levelno >= logging.ERROR and "disconnected-role-oauth" in r.getMessage()
    ]
    assert oauth_errors == []

    unexpected_errors = [
        r for r in caplog.records
        if r.levelno >= logging.ERROR and "broken-model" in r.getMessage()
    ]
    assert len(unexpected_errors) == 1
    assert unexpected_errors[0].exc_info is not None
