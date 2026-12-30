"""Canonical one-shot LLM call wrapper.

``LLMService.complete`` is the single entry point every server-layer utility
should use when it needs a single-shot LLM invocation (structured output or
free-form text). It delegates credential resolution to
``resolve_llm_config`` — the same function the chat workflow uses — so BYOK, Anthropic/Codex OAuth, custom providers, and
user-preferred models are all respected automatically. Contrast with direct
``create_llm(model_name)`` calls, which always bill through the platform key
regardless of what the user has configured.

Two code paths:

- ``user_id=None`` — system/scheduled task, no per-user resolution. Uses
  the deployment's model for ``slot`` (or ``request_model``) with platform
  credentials. No DB hit.
- ``user_id="..."`` — full user-aware resolution through
  ``resolve_llm_config``. A ``platform_key_fallback`` log is emitted
  whenever ``credential_source`` is not OAUTH or BYOK (i.e. the user's own
  credential did NOT pay for the call). This fires for both the eager-PLATFORM
  case (``llm_client`` already set by resolver) and the lazy-NONE case
  (``llm_client`` is None → ``create_llm`` fallback).

Its callers include thread titles, the insight service, and MCP server
descriptions. The interface accepts both structured
(``response_schema=Type[BaseModel]``) and free-form (``response_schema=None``)
modes. A caller working for one thread names it (``between_turns``), which
records the call's usage there; the rest are recorded nowhere yet, since a
usage row names a thread.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any, Literal, Type, TypeVar

from pydantic import BaseModel

from harness.config.agent import CredentialSource
# DALTON-HOOK(complete-parse-failure-billing): mark collector active before credential/config resolution.
from src.llms.api_call import ask_at_its_speed, make_api_call, mark_api_call_tracking_active
from src.llms.content_utils import format_llm_content
from src.llms.llm import create_llm
from src.server.services.persistence.between_turns import BetweenTurns, recorded
# DALTON-HOOK(background-effort-low): default system Background-slot calls to low effort.
from .config import background_default_effort, resolve_llm_config, slot_model

T = TypeVar("T", bound=BaseModel)


class LLMService:
    """Generic one-shot LLM call wrapper with user-aware credential resolution."""

    def __init__(self, *, agent_config: Any, logger: logging.Logger | None = None) -> None:
        self._agent_config = agent_config
        self._logger = logger or logging.getLogger(__name__)

    async def _build_system_client(
        self, model_name: str, *, reasoning_effort: str | None = None
    ) -> Any:
        """DALTON-HOOK(team-model-catalog): resolve catalog-defined variants asynchronously via bound credentials."""
        from src.llms.llm import LLM as LLMFactory

        mc = LLMFactory.get_model_config()
        m_cfg = mc.get_model_config(model_name)
        prov = str(m_cfg.get("provider") or "") if isinstance(m_cfg, dict) else ""
        if prov and mc.get_provider_info(prov).get("catalog_defined") is True:
            from src.dalton.services.team_model_catalog.transport import (
                resolve_catalog_variant_binding_async,
            )

            binding = await resolve_catalog_variant_binding_async(prov, model_key=model_name)
            return create_llm(
                model_name,
                api_key=binding["api_key"],
                base_url=binding["bound_base_url"],
                reasoning_effort=reasoning_effort,
                egress_transport=binding["egress_transport"],
                follow_redirects=False,
                _catalog_credential_source=binding["credential_source"],
            )
        return create_llm(model_name, reasoning_effort=reasoning_effort)

    async def complete(
        self,
        *,
        user_id: str | None,
        user_prompt: str,
        system_prompt: str | None = None,
        response_schema: Type[T] | None = None,
        slot: Literal["background", "primary"] = "background",
        request_model: str | None = None,
        is_byok: bool = True,
        reasoning_effort: str | None = None,
        waited_on: bool = False,
        timeout: float | None = None,
        disable_tracing: bool = True,
        return_token_usage: bool = False,
        # DALTON-HOOK(workspace-dedup): opt-in guard to ignore user custom models/providers and use built-in catalog entries only.
        ignore_custom_models: bool = False,
        between_turns: BetweenTurns | None = None,
    ) -> Any:
        """Run a single-shot LLM call.

        ``between_turns`` names the thread the call is made for, which its
        usage is then recorded on; without it the call is recorded nowhere.
        ``waited_on`` is a call somebody will see the answer of in seconds, or
        that gives up after a few: it runs at standard speed. Any other runs
        at the speed the user picked for background work. ``timeout`` is the
        seconds each try may take: a Flex one that runs past it is asked again
        at standard speed, which a limit around the whole call would cut off.

        Returns:
            - ``response_schema=None`` → the answer's text, without its reasoning.
            - ``response_schema=MyModel`` → validated pydantic instance.
            - ``return_token_usage=True`` → ``(response, token_usage_dict)`` tuple.
        """
        # DALTON-HOOK(complete-parse-failure-billing): notify active usage collector before config/credential
        # resolution so pre-send timeouts during resolve_llm_config are distinguished from unknown in-flight calls.
        mark_api_call_tracking_active()
        if user_id is None:
            # Scheduled task / system warmup — no BYOK/OAuth lookup, use
            # platform default. ``resolve_llm_config`` is typed ``user_id: str``
            # and makes a DB lookup via ``get_model_preference``; skipping it
            # keeps system callers DB-free.
            model_name = request_model or slot_model(self._agent_config.llm, slot)
            # DALTON-HOOK(background-effort-low): system Background-slot calls with no
            # model or effort named default to low on models with a reasoning ladder.
            effort = (
                background_default_effort({}, model_name)
                if slot == "background" and request_model is None and reasoning_effort is None
                else reasoning_effort
            )
            # DALTON-HOOK(team-model-catalog): system calls on catalog-defined variants use dedicated bound credentials + CatalogVariantTransport (zero env_key).
            llm = await self._build_system_client(model_name, reasoning_effort=effort)
        else:
            resolved_config = await resolve_llm_config(
                base_config=self._agent_config,
                user_id=user_id,
                request_model=request_model,
                is_byok=is_byok,
                slot=slot,
                reasoning_effort=reasoning_effort,
                speed="standard" if waited_on else None,
                user_facing=False,
                # DALTON-HOOK(workspace-dedup): forward ignore_custom_models only when requested.
                **({"ignore_custom_models": True} if ignore_custom_models else {}),
            )
            llm = resolved_config.llm_client
            effective_model = slot_model(resolved_config.llm, slot)
            if llm is None:
                # No BYOK / OAuth configured and no reasoning override — fall
                # back to a platform-keyed (or catalog-variant-bound) client.
                # DALTON-HOOK(team-model-catalog): bind dedicated variant credential if catalog_defined.
                llm = await self._build_system_client(
                    effective_model, reasoning_effort=reasoning_effort
                )
            if resolved_config.credential_source not in (
                CredentialSource.OAUTH,
                CredentialSource.BYOK,
            ):
                self._logger.info(
                    "llm_service.platform_key_fallback",
                    extra={
                        "user_id": user_id,
                        "model": effective_model,
                        "slot": slot,
                        "credential_source": str(resolved_config.credential_source),
                    },
                )

        # DALTON-HOOK(bot-background-billing): admit and claim journal with the resolved model before sending.
        from src.dalton.llm.complete import notify_resolved_complete_model
        await notify_resolved_complete_model(model_name if user_id is None else effective_model, llm)

        # DALTON-HOOK(oauth-refresh-direct): this is the server-side one-shot
        # path (titles, extractions, probes via LLMService) — no resilience
        # middleware here, so a mid-session OAuth 401 rebuilds the client once
        # and retries the same call.
        from src.dalton.llm.oauth_refresh import call_with_oauth_refresh

        async def _call(client: Any) -> Any:
            return await make_api_call(
                client,
                system_prompt=system_prompt or "",
                user_prompt=user_prompt,
                response_schema=response_schema,
                return_token_usage=return_token_usage,
                disable_tracing=disable_tracing,
            )

        async with (
            recorded(between_turns, user_id, traced=not disable_tracing)
            if between_turns and user_id else contextlib.nullcontext()
        ):
            answer = await call_with_oauth_refresh(
                llm, lambda c: ask_at_its_speed(c, _call, timeout=timeout)
            )
        if response_schema is not None:
            return answer
        # A model that reasons answers in blocks, its reasoning among them.
        if return_token_usage:
            content, usage = answer
            return format_llm_content(content)["text"], usage
        return format_llm_content(answer)["text"]
