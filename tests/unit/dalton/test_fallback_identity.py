"""A single-call fallback tells a non-Claude model which model it is standing in for."""
# ruff: noqa: F811 - `events` is a fixture

import pytest
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage

from harness.agent.middleware.model_resilience import ModelResilienceMiddleware
from tests.unit.middleware.test_model_resilience import _FakeModel, _status_error, events  # noqa: F401


class TestFallbackIdentity:
    """A single-call non-Claude fallback tells the fallback model which model
    it is and which server-designated model it stands in for,
    on both main-agent and subagent paths; Claude fallbacks stay untouched so
    ``SystemPinMiddleware`` preserves the pinned system prompt for bound thinking."""

    @staticmethod
    def _system_text(req) -> str:
        msg = req.system_message
        if msg is None:
            return ""
        if isinstance(msg.content, str):
            return msg.content
        return "\n".join(
            b["text"] if isinstance(b, dict) else str(b) for b in msg.content
        )

    @pytest.mark.asyncio
    async def test_main_agent_non_claude_fallback_names_fallback_and_primary_model(
        self, events, monkeypatch
    ):
        from types import SimpleNamespace

        from langchain.agents.middleware.types import ModelRequest
        from langchain_core.messages import HumanMessage, SystemMessage

        manifest = {
            "claude-primary": {"display_name": "Claude Primary"},
            "gpt-fallback": {"display_name": "GPT Fallback"},
        }
        monkeypatch.setattr(
            "src.llms.llm.LLM.get_model_config",
            lambda: SimpleNamespace(
                get_model_config=manifest.get,
                get_provider_info=lambda route: {"sdk": "anthropic"} if route == "anthropic" else {},
            ),
        )

        primary = _FakeModel("claude-primary")
        primary.metadata = {"manifest_model": "claude-primary", "reasoning_effort": "high"}
        fallback = _FakeModel("gpt-fallback")
        fallback.metadata = {"manifest_model": "gpt-fallback"}

        mw = ModelResilienceMiddleware(
            primary_name="claude-primary",
            primary_client=primary,
            fallbacks=[("gpt-fallback", fallback)],
            max_retries=0,
            initial_delay=0.0,
            jitter=False,
        )
        seen_texts: list[str] = []

        async def handler(req: ModelRequest) -> ModelResponse:
            # Simulate BaselineContextMiddleware appending the frozen <model> block.
            baseline_system = SystemMessage(
                content=[
                    *(req.system_message.content_blocks if req.system_message else []),
                    {
                        "type": "text",
                        "text": (
                            "\n\n<model>\nYou run on Claude Primary (claude-primary), "
                            "reasoning effort high. This is the server-designated model "
                            "for the thread.\n</model>"
                        ),
                    },
                ]
            )
            seen_texts.append(self._system_text(req.override(system_message=baseline_system)))
            if req.model is primary:
                raise _status_error("overloaded", status=503)
            return ModelResponse(result=[AIMessage("ok", id="a-fb")])

        request = ModelRequest(
            model=primary,
            messages=[HumanMessage("what model are you?")],
            system_message=SystemMessage(content="Base system prompt."),
        )
        result = await mw.awrap_model_call(request, handler)

        assert isinstance(result, ModelResponse)
        assert len(seen_texts) == 2
        assert "[Fallback call]" not in seen_texts[0]
        assert (
            "[Fallback call] This individual call was moved to fallback model "
            "GPT Fallback (gpt-fallback); the model the server designated for this run "
            "is Claude Primary (claude-primary), reasoning effort high."
        ) in seen_texts[1]
        assert "You run on Claude Primary (claude-primary)" in seen_texts[1]

    @pytest.mark.asyncio
    async def test_claude_fallback_keeps_system_pin_intact_with_bound_thinking(
        self, events, monkeypatch
    ):
        from types import SimpleNamespace

        from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest
        from langchain_core.messages import HumanMessage, SystemMessage

        from ptc_agent.agent.middleware.runtime_context.frozen_prompt import (
            STATE_SYSTEM_PIN,
            SystemPinMiddleware,
        )

        manifest = {
            "gpt-primary": {"display_name": "GPT Primary"},
            "claude-fallback": {"display_name": "Claude Fallback"},
        }
        monkeypatch.setattr(
            "src.llms.llm.LLM.get_model_config",
            lambda: SimpleNamespace(
                get_model_config=manifest.get,
                get_provider_info=lambda route: (
                    {"sdk": "anthropic", "reasoning_binds_prefix": True}
                    if route == "anthropic"
                    else {}
                ),
            ),
        )

        primary = _FakeModel("gpt-primary")
        primary.metadata = {"manifest_model": "gpt-primary"}
        fallback = _FakeModel("claude-fallback")
        fallback.metadata = {"manifest_model": "claude-fallback"}

        mw = ModelResilienceMiddleware(
            primary_name="gpt-primary",
            primary_client=primary,
            fallbacks=[("claude-fallback", fallback)],
            max_retries=0,
            initial_delay=0.0,
            jitter=False,
        )
        pin_mw = SystemPinMiddleware()
        seen_texts: list[str] = []

        async def terminal(req: ModelRequest) -> ModelResponse:
            seen_texts.append(self._system_text(req))
            if req.model is primary:
                raise _status_error("forbidden", status=403)
            return ModelResponse(result=[AIMessage("claude ok", id="a-claude")])

        async def through_pin(req: ModelRequest):
            return await pin_mw.awrap_model_call(req, terminal)

        bound_thinking = AIMessage(
            content=[
                {"type": "thinking", "thinking": "t", "signature": "sig"},
                {"type": "text", "text": "prev"},
            ],
            response_metadata={"reasoning_origin": "anthropic"},
            id="a-prev",
        )
        pinned_content = "Pinned system prompt."
        request = ModelRequest(
            model=primary,
            messages=[HumanMessage("q1"), bound_thinking, HumanMessage("q2")],
            system_message=SystemMessage(content="Updated build system prompt."),
            state={
                "messages": [],
                STATE_SYSTEM_PIN: {
                    "model": "claude-fallback",
                    "content": pinned_content,
                },
            },
        )
        result = await mw.awrap_model_call(request, through_pin)

        assert len(seen_texts) == 2
        assert "[Fallback call]" not in seen_texts[1]
        assert seen_texts[1] == pinned_content
        if isinstance(result, ExtendedModelResponse):
            pin_update = (result.command.update or {}).get(STATE_SYSTEM_PIN)
            if pin_update is not None:
                assert "[Fallback call]" not in str(pin_update.get("content", ""))

        # When STATE_SYSTEM_PIN is empty, storing the pin for a Claude fallback
        # must also never persist a [Fallback call] note into STATE_SYSTEM_PIN.
        seen_texts.clear()
        fresh_request = ModelRequest(
            model=primary,
            messages=[HumanMessage("q1")],
            system_message=SystemMessage(content="Clean system prompt."),
            state={"messages": []},
        )
        fresh_result = await mw.awrap_model_call(fresh_request, through_pin)
        assert isinstance(fresh_result, ExtendedModelResponse)
        stored_pin = (fresh_result.command.update or {})[STATE_SYSTEM_PIN]
        assert stored_pin["model"] == "claude-fallback"
        assert stored_pin["content"] == "Clean system prompt."
        assert "[Fallback call]" not in str(stored_pin["content"])

    @pytest.mark.asyncio
    async def test_subagent_on_own_model_names_its_own_designated_model(
        self, events, monkeypatch
    ):
        from types import SimpleNamespace

        from langchain.agents.middleware.types import ModelRequest
        from langchain_core.messages import HumanMessage, SystemMessage

        manifest = {
            "main-model": {"display_name": "Main Model"},
            "sub-model": {"display_name": "Sub Model"},
            "spare-model": {"display_name": "Spare Model"},
        }
        monkeypatch.setattr(
            "src.llms.llm.LLM.get_model_config",
            lambda: SimpleNamespace(
                get_model_config=manifest.get,
                get_provider_info=lambda route: {"sdk": "anthropic"} if route == "anthropic" else {},
            ),
        )

        main_client = _FakeModel("main-model")
        sub_client = _FakeModel("sub-model")
        sub_client.metadata = {"manifest_model": "sub-model", "reasoning_effort": "low"}
        spare_client = _FakeModel("spare-model")
        spare_client.metadata = {"manifest_model": "spare-model"}

        mw = ModelResilienceMiddleware(
            primary_name="main-model",
            primary_client=main_client,
            fallbacks=[("spare-model", spare_client)],
            initial_delay=0.0,
            jitter=False,
        )
        seen_texts: list[str] = []

        async def handler(req: ModelRequest) -> ModelResponse:
            seen_texts.append(self._system_text(req))
            if req.model is sub_client:
                raise _status_error("bad request", status=400)
            return ModelResponse(result=[AIMessage("sub ok")])

        request = ModelRequest(
            model=sub_client,
            messages=[HumanMessage("run subtask")],
            system_message=SystemMessage(content="Subagent prompt."),
        )
        result = await mw.awrap_model_call(request, handler)

        assert isinstance(result, ModelResponse)
        assert len(seen_texts) == 2
        assert "[Fallback call]" not in seen_texts[0]
        assert (
            "[Fallback call] This individual call was moved to fallback model "
            "Spare Model (spare-model); the model the server designated for this run "
            "is Sub Model (sub-model), reasoning effort low."
        ) in seen_texts[1]
        assert "Main Model" not in seen_texts[1]

    @pytest.mark.asyncio
    async def test_sync_fallback_request_names_fallback_and_primary_model(self, events):
        from langchain.agents.middleware.types import ModelRequest
        from langchain_core.messages import HumanMessage, SystemMessage

        primary = _FakeModel("primary-sync")
        fallback = _FakeModel("fallback-sync")
        mw = ModelResilienceMiddleware(
            primary_name="primary-sync",
            primary_client=primary,
            fallbacks=[("fallback-sync", fallback)],
            initial_delay=0.0,
            jitter=False,
        )
        seen_texts: list[str] = []

        async def handler(req: ModelRequest) -> ModelResponse:
            seen_texts.append(self._system_text(req))
            if req.model is primary:
                raise _status_error("bad request", status=400)
            return ModelResponse(result=[AIMessage("ok")])

        request = ModelRequest(
            model=primary,
            messages=[HumanMessage("hi")],
            system_message=SystemMessage(content="Sync prompt."),
        )
        await mw.awrap_model_call(request, handler)

        assert len(seen_texts) == 2
        assert "[Fallback call]" not in seen_texts[0]
        assert "fallback model fallback-sync" in seen_texts[1]
        assert "is primary-sync." in seen_texts[1]

    @pytest.mark.asyncio
    async def test_prefix_binding_non_claude_fallback_gets_no_identity_note(
        self, events, monkeypatch
    ):
        """GPT-6.2 binds its reasoning to the prefix too (upstream #844), so a
        fallback to it must leave the system message byte for byte: no
        ``[Fallback call]`` note that would unbind its reasoning or land in
        the stored pin."""
        from types import SimpleNamespace

        from langchain.agents.middleware.types import ModelRequest
        from langchain_core.messages import HumanMessage, SystemMessage

        from ptc_agent.agent.middleware import thinking_binding

        manifest = {
            "glm-primary": {"display_name": "GLM Primary"},
            "gpt-6.2-sol": {"display_name": "GPT-6.2 Sol"},
        }
        monkeypatch.setattr(
            "src.llms.llm.LLM.get_model_config",
            lambda: SimpleNamespace(get_model_config=manifest.get, get_provider_info=lambda route: {}),
        )
        primary = _FakeModel("glm-primary")
        primary.metadata = {"manifest_model": "glm-primary"}
        fallback = _FakeModel("gpt-6.2-sol")
        fallback.metadata = {"manifest_model": "gpt-6.2-sol"}
        monkeypatch.setattr(
            thinking_binding, "binds_reasoning", lambda model: model is fallback
        )
        mw = ModelResilienceMiddleware(
            primary_name="glm-primary",
            primary_client=primary,
            fallbacks=[("gpt-6.2-sol", fallback)],
            max_retries=0,
            initial_delay=0.0,
            jitter=False,
        )
        seen_texts: list[str] = []

        async def handler(req: ModelRequest) -> ModelResponse:
            seen_texts.append(self._system_text(req))
            if req.model is primary:
                raise _status_error("forbidden", status=403)
            return ModelResponse(result=[AIMessage("sol ok", id="a-sol")])

        request = ModelRequest(
            model=primary,
            messages=[HumanMessage("q1")],
            system_message=SystemMessage(content="Build system prompt."),
            state={"messages": []},
        )
        await mw.awrap_model_call(request, handler)

        assert len(seen_texts) == 2
        assert seen_texts[1] == "Build system prompt."
        assert "[Fallback call]" not in seen_texts[1]
