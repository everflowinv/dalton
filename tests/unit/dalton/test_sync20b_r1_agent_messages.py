"""sync20b round 1: message_agent security conditions (§10.1 #4),
conservative turn-source handling (unattended_fallback, cos_verbatim,
purge_fence), and §4 default-branch confirmations."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec, patch

import pytest

from src.dalton import cos_verbatim
from src.dalton.llm import thread_model_dalton, unattended_fallback
from src.dalton.services import automation_thread_model, purge_fence
from src.dalton.share_redaction import StrictNoFilesShareRedactor
from src.dalton.sharing import (
    is_agent_message_recipient_allowed,
    resolve_turn_origin_channel,
)
from src.dalton.tools import calendar_tools
from src.dalton.turn_origin import is_in_app_only_notification

OWNER_B = "11111111-1111-1111-1111-111111111111"
COLLEAGUE_A = "22222222-2222-2222-2222-222222222222"
SENDER_THREAD = "33333333-3333-3333-3333-333333333333"
COLLEAGUE_THREAD = "44444444-4444-4444-4444-444444444444"
WS_B = "55555555-5555-5555-5555-555555555555"


# ---------------------------------------------------------------------------
# §10.1 #4 Condition ①: main agent binds message_agent in both profiles and omits on shared turns
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("profile", ["everflow", "core"])
def test_main_agent_binds_message_agent_in_both_profiles_and_omits_on_shared_turns(
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
) -> None:
    """Both profiles (everflow / core) bind ``message_agent`` on owner turns
    (``own_data=True``) and omit it on shared-workspace turns (``own_data=False``)."""
    import harness.agent.agent as agent_mod
    from harness.agent.agent import AgentBuilder
    from harness.agent.middleware.compaction import compact as compact_mod
    from harness.config.agent import AgentConfig, LLMConfig
    from harness.config.core import (
        DaytonaConfig,
        FilesystemConfig,
        LoggingConfig,
        MCPConfig,
        SandboxConfig,
        SecurityConfig,
    )
    from harness.core.mcp_registry import MCPRegistry
    from harness.core.paths import SandboxLayout, WorkspaceLayout
    from harness.core.project_context import ProjectContext
    from harness.core.sandbox import Sandbox
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langgraph.graph.state import CompiledStateGraph
    from langgraph.store.base import BaseStore
    from src.dalton import settings as dalton_settings

    monkeypatch.setenv("DALTON_PROFILE", profile)
    monkeypatch.setenv("APP_ENV", "dalton" if profile == "everflow" else "core")
    dalton_settings._clear_dalton_config_caches()

    llm = GenericFakeChatModel(messages=iter([]))
    monkeypatch.setattr(
        AgentConfig,
        "get_llm_client",
        create_autospec(AgentConfig.get_llm_client, return_value=llm),
    )
    monkeypatch.setattr(
        compact_mod,
        "create_llm",
        create_autospec(compact_mod.create_llm, return_value=llm),
    )

    captured: list[dict[str, Any]] = []

    def _fake_create_agent(_model: Any, **built: Any) -> Any:
        captured.append(built)
        graph = create_autospec(CompiledStateGraph, instance=True)
        graph.with_config.return_value = graph
        return graph

    monkeypatch.setattr(
        agent_mod,
        "create_agent",
        create_autospec(agent_mod.create_agent, side_effect=_fake_create_agent),
    )

    cfg = AgentConfig(
        llm=LLMConfig(name="gpt-5"),
        security=SecurityConfig(),
        logging=LoggingConfig(),
        sandbox=SandboxConfig(daytona=DaytonaConfig(api_key="test")),
        mcp=MCPConfig(),
        filesystem=FilesystemConfig(enable_path_validation=False),
    )
    builder = AgentBuilder(cfg)
    sandbox = create_autospec(Sandbox(cfg.to_core_config()), instance=True)
    sandbox.config = cfg.to_core_config()
    sandbox.working_dir = "/home/daytona"
    sandbox.layout = SandboxLayout("/home/daytona")
    sandbox.workspace.return_value = WorkspaceLayout("/home/daytona", "ws-b")
    sandbox.skills_manifest = None
    sandbox.livefs = None
    sandbox.transcripts = None
    mcp_registry = create_autospec(MCPRegistry(cfg.to_core_config()), instance=True)
    mcp_registry.connectors = {}
    mcp_registry.get_all_tools.return_value = {}
    store = create_autospec(BaseStore, instance=True)
    project = ProjectContext(workspace_id=WS_B, dir_name="ws-b")

    try:
        # Owner turn: message_agent IS bound in both profiles.
        builder.build(
            sandbox=sandbox,
            mcp_registry=mcp_registry,
            llm=llm,
            thread_id="th-owner-1",
            user_id=OWNER_B,
            owner_id=OWNER_B,
            workspace_owner_id=OWNER_B,
            own_data=True,
            store=store,
            project=project,
        )
        owner_tools = {t.name for t in captured[-1]["tools"]}
        assert "message_agent" in owner_tools

        # Shared workspace turn (own_data=False): message_agent is NOT bound.
        builder.build(
            sandbox=sandbox,
            mcp_registry=mcp_registry,
            llm=llm,
            thread_id="th-shared-1",
            user_id=COLLEAGUE_A,
            owner_id=OWNER_B,
            workspace_owner_id=OWNER_B,
            own_data=False,
            store=store,
            project=project,
        )
        shared_tools = {t.name for t in captured[-1]["tools"]}
        assert "message_agent" not in shared_tools
    finally:
        dalton_settings._clear_dalton_config_caches()


def test_turn_origin_omits_message_agent_clause_when_own_data_false() -> None:
    """``build_turn_context`` omits the ``message_agent`` reports_back clause when
    ``own_data=False`` (shared workspace or colleague turn) and includes it when
    ``own_data=True`` (owner turn)."""
    from src.server.handlers.chat.request_prep import PriorThread, build_turn_context
    from src.server.models.chat import ChatRequest, ThreadOrigin

    req = ChatRequest(
        origin=ThreadOrigin(type="agent", agent="chief_of_staff", id="cos-1"),
        origin_home_thread_id="cos-1",
    )
    ctx_colleague = build_turn_context(
        req,
        PriorThread(),
        user_profile=None,
        own_data=False,
    )
    assert ctx_colleague.origin is not None
    assert ctx_colleague.origin.reports_back is None

    ctx_owner = build_turn_context(
        req,
        PriorThread(),
        user_profile=None,
        own_data=True,
    )
    assert ctx_owner.origin is not None
    assert ctx_owner.origin.reports_back is not None


def test_colleague_turn_via_build_kwargs_omits_message_agent_while_keeping_own_data_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real ``AgentInputs.build_kwargs()`` -> ``AgentBuilder.build()`` keeps
    ``own_data=True`` on colleague turns (so ``RunWorkflow`` built-in workflows,
    read-only workspace memory route, and no ``SenderNamingMiddleware`` are
    preserved) while closing owner personal memory routes and omitting
    ``message_agent``; owner turns bind ``message_agent`` and personal memory."""
    import harness.agent.agent as agent_mod
    from harness.agent.agent import AgentBuilder
    from harness.agent.middleware.compaction import compact as compact_mod
    from harness.config.agent import AgentConfig, LLMConfig
    from harness.config.core import (
        DaytonaConfig,
        FilesystemConfig,
        LoggingConfig,
        MCPConfig,
        SandboxConfig,
        SecurityConfig,
    )
    from harness.core.mcp_registry import MCPRegistry
    from harness.core.paths import SandboxLayout, WorkspaceLayout
    from harness.core.project_context import ProjectContext
    from harness.core.sandbox import Sandbox
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langgraph.graph.state import CompiledStateGraph
    from langgraph.store.base import BaseStore
    from src.server import runtime as app_runtime
    from src.server.services.computer_manager._types import WorkspaceToolView
    from src.server.services.egress.direct_tools import DirectMCPBinding
    from src.server.services.shared_workspaces.turn import TurnIdentity
    from src.server.services.thread_agent import AgentInputs

    llm = GenericFakeChatModel(messages=iter([]))
    monkeypatch.setattr(
        AgentConfig,
        "get_llm_client",
        create_autospec(AgentConfig.get_llm_client, return_value=llm),
    )
    monkeypatch.setattr(
        compact_mod,
        "create_llm",
        create_autospec(compact_mod.create_llm, return_value=llm),
    )

    captured: list[dict[str, Any]] = []
    captured_fs: list[Any] = []
    real_build_fs = agent_mod.build_filesystem_backend

    def _capture_fs(*args: Any, **kwargs: Any) -> Any:
        result = real_build_fs(*args, **kwargs)
        captured_fs.append(result[0])
        return result

    monkeypatch.setattr(
        agent_mod,
        "build_filesystem_backend",
        create_autospec(real_build_fs, side_effect=_capture_fs),
    )

    def _fake_create_agent(_model: Any, **built: Any) -> Any:
        captured.append(built)
        graph = create_autospec(CompiledStateGraph, instance=True)
        graph.with_config.return_value = graph
        return graph

    monkeypatch.setattr(
        agent_mod,
        "create_agent",
        create_autospec(agent_mod.create_agent, side_effect=_fake_create_agent),
    )

    cfg = AgentConfig(
        llm=LLMConfig(name="gpt-5"),
        security=SecurityConfig(),
        logging=LoggingConfig(),
        sandbox=SandboxConfig(daytona=DaytonaConfig(api_key="test")),
        mcp=MCPConfig(),
        filesystem=FilesystemConfig(enable_path_validation=False),
    )
    builder = AgentBuilder(cfg)
    sandbox = create_autospec(Sandbox(cfg.to_core_config()), instance=True)
    sandbox.config = cfg.to_core_config()
    sandbox.working_dir = "/home/daytona"
    sandbox.layout = SandboxLayout("/home/daytona")
    sandbox.workspace.return_value = WorkspaceLayout("/home/daytona", "ws-b")
    sandbox.skills_manifest = None
    sandbox.livefs = None
    sandbox.transcripts = None
    mcp_registry = create_autospec(MCPRegistry(cfg.to_core_config()), instance=True)
    mcp_registry.connectors = {}
    mcp_registry.get_all_tools.return_value = {}
    store = create_autospec(BaseStore, instance=True)
    monkeypatch.setattr(app_runtime, "store", store)
    project = ProjectContext(workspace_id=WS_B, dir_name="ws-b")
    tool_view = create_autospec(WorkspaceToolView, instance=True)
    direct_mcp = create_autospec(DirectMCPBinding, instance=True)

    owner_inputs = AgentInputs(
        identity=TurnIdentity(sender=OWNER_B, owner=OWNER_B, recorded_as=OWNER_B),
        workspace_owner_id=OWNER_B,
        thread_id="th-owner-kw",
        workspace_id=WS_B,
        role="analyst",
        project=project,
        tool_view=tool_view,
        user_profile=None,
        direct_mcp=direct_mcp,
        computer_id="comp-1",
    )
    owner_kw = owner_inputs.build_kwargs()
    assert owner_kw["own_data"] is True
    assert "workspace_owner_id" not in owner_kw

    builder.build(
        sandbox=sandbox,
        mcp_registry=mcp_registry,
        llm=llm,
        thread_id=owner_kw["thread_id"],
        user_id=owner_kw["user_id"],
        owner_id=owner_kw["owner_id"],
        own_data=owner_kw["own_data"],
        store=owner_kw["store"],
        project=owner_kw["project"],
    )
    assert "message_agent" in {t.name for t in captured[-1]["tools"]}

    colleague_inputs = AgentInputs(
        identity=TurnIdentity(sender=COLLEAGUE_A, owner=OWNER_B, recorded_as=COLLEAGUE_A),
        workspace_owner_id=OWNER_B,
        thread_id="th-colleague-kw",
        workspace_id=WS_B,
        role="analyst",
        project=project,
        tool_view=tool_view,
        user_profile=None,
        direct_mcp=direct_mcp,
        computer_id="comp-1",
    )
    colleague_kw = colleague_inputs.build_kwargs()
    assert colleague_kw["own_data"] is True
    assert colleague_kw["workspace_owner_id"] == OWNER_B

    builder.build(
        sandbox=sandbox,
        mcp_registry=mcp_registry,
        llm=llm,
        thread_id=colleague_kw["thread_id"],
        user_id=colleague_kw["user_id"],
        owner_id=colleague_kw["owner_id"],
        workspace_owner_id=colleague_kw["workspace_owner_id"],
        own_data=colleague_kw["own_data"],
        store=colleague_kw["store"],
        project=colleague_kw["project"],
    )
    colleague_tools = {t.name for t in captured[-1]["tools"]}
    colleague_middleware = [type(m).__name__ for m in captured[-1]["middleware"]]
    assert "message_agent" not in colleague_tools
    assert "RunWorkflow" in colleague_tools
    assert "SenderNamingMiddleware" not in colleague_middleware

    colleague_fs = captured_fs[-1]
    user_memory_routes = [
        route
        for route in colleague_fs._routes
        if route.root_prefix.rstrip("/").endswith("/.agents/user/memory")
    ]
    assert user_memory_routes == []
    workspace_memory_routes = [
        route
        for route in colleague_fs._routes
        if route.root_prefix.rstrip("/").endswith("/.agents/memory")
    ]
    assert len(workspace_memory_routes) == 1
    assert workspace_memory_routes[0]._read_only is True


@pytest.mark.asyncio
async def test_agent_run_passes_own_data_false_on_colleague_turn_and_true_on_owner_turn() -> None:
    """``astream_agent_workflow`` passes ``own_data=False`` to ``build_turn_context``
    on colleague turns (omitting ``reports_back``) and ``own_data=True`` on owner turns."""
    from harness.config.agent import AgentConfig, LLMConfig
    from harness.config.core import (
        DaytonaConfig,
        FilesystemConfig,
        LoggingConfig,
        MCPConfig,
        SandboxConfig,
        SecurityConfig,
    )
    from src.server.handlers.chat import agent_run as ar
    from src.server.handlers.chat.request_prep import PriorThread, build_turn_context
    from src.server.models.chat import ChatRequest, ThreadOrigin
    from src.server.services.report_back.handoff.carry import PriorAttempt
    from src.server.services.shared_workspaces.turn import TurnIdentity
    from src.server.services.turn_runtime import TurnRoute
    from src.server.services.workspace_manager import WorkspaceManager

    class _StopAfterTurnContext(Exception):
        pass

    async def _run_to_turn_context(
        *,
        sender_id: str,
        workspace_owner_id: str,
    ) -> tuple[bool | None, Any]:
        recorded: list[tuple[bool | None, Any]] = []

        def _capture_turn_context(*args: Any, **kwargs: Any) -> Any:
            ctx = build_turn_context(*args, **kwargs)
            recorded.append((kwargs.get("own_data"), ctx))
            raise _StopAfterTurnContext()

        cfg = AgentConfig(
            llm=LLMConfig(name="gpt-5"),
            security=SecurityConfig(),
            logging=LoggingConfig(),
            sandbox=SandboxConfig(daytona=DaytonaConfig(api_key="test")),
            mcp=MCPConfig(),
            filesystem=FilesystemConfig(enable_path_validation=False),
        )
        wm = create_autospec(WorkspaceManager, instance=True)
        wm.has_ready_session.return_value = True
        req = ChatRequest(
            workspace_id=WS_B,
            origin=ThreadOrigin(type="agent", agent="chief_of_staff", id="cos-1"),
            origin_home_thread_id="cos-1",
        )
        identity = TurnIdentity(
            sender=sender_id,
            owner=workspace_owner_id,
            recorded_as=sender_id,
        )
        route = TurnRoute(WS_B, "analyst", workspace_owner_id)
        with (
            patch.object(ar.runtime, "agent_config", cfg),
            patch.object(
                ar.WorkspaceManager,
                "get_instance",
                create_autospec(ar.WorkspaceManager.get_instance, return_value=wm),
            ),
            patch.object(
                ar,
                "dedup_retransmit_or_raise",
                create_autospec(ar.dedup_retransmit_or_raise, return_value=None),
            ),
            patch.object(
                ar,
                "wait_or_steer",
                create_autospec(ar.wait_or_steer, return_value=(True, None)),
            ),
            patch.object(
                ar,
                "ensure_thread",
                create_autospec(ar.ensure_thread, return_value=PriorThread()),
            ),
            patch.object(
                ar,
                "retried_on_its_surface",
                create_autospec(ar.retried_on_its_surface, return_value=(req, False)),
            ),
            patch.object(
                ar.carry,
                "prior_attempt",
                create_autospec(
                    ar.carry.prior_attempt,
                    return_value=PriorAttempt(latest=None, retried=None),
                ),
            ),
            patch.object(
                ar,
                "read_disk_notice",
                create_autospec(ar.read_disk_notice, return_value=(None, False)),
            ),
            patch(
                "src.server.services.shared_workspaces.turn.get_user_profile_for_prompt",
                create_autospec(
                    __import__(
                        "src.server.services.shared_workspaces.turn",
                        fromlist=["get_user_profile_for_prompt"],
                    ).get_user_profile_for_prompt,
                    return_value=None,
                ),
            ),
            patch.object(
                ar.HomeTurnStart,
                "read",
                create_autospec(
                    ar.HomeTurnStart.read,
                    return_value=ar.HomeTurnStart(workspace_id=WS_B),
                ),
            ),
            patch.object(
                ar,
                "read_saved_from_thread",
                create_autospec(ar.read_saved_from_thread, return_value=None),
            ),
            patch.object(
                ar,
                "build_turn_context",
                create_autospec(ar.build_turn_context, side_effect=_capture_turn_context),
            ),
        ):
            gen = ar.astream_agent_workflow(
                request=req,
                thread_id=COLLEAGUE_THREAD,
                run_id="r-colleague-ctx",
                user_input="check filing",
                user_id=sender_id,
                route=route,
                identity=identity,
                is_byok=False,
                config=cfg,
                extra_configurable={"workspace_owner_id": workspace_owner_id},
            )
            try:
                async for _ in gen:
                    pass
            except _StopAfterTurnContext:
                pass
            finally:
                await gen.aclose()

        assert len(recorded) == 1
        return recorded[0]

    colleague_own_data, colleague_ctx = await _run_to_turn_context(
        sender_id=COLLEAGUE_A,
        workspace_owner_id=OWNER_B,
    )
    assert colleague_own_data is False
    assert colleague_ctx.origin is not None
    assert colleague_ctx.origin.reports_back is None

    owner_own_data, owner_ctx = await _run_to_turn_context(
        sender_id=OWNER_B,
        workspace_owner_id=OWNER_B,
    )
    assert owner_own_data is True
    assert owner_ctx.origin is not None
    assert owner_ctx.origin.reports_back is not None


# ---------------------------------------------------------------------------
# §10.1 #4 Condition ②: owner cannot target colleague's thread in own workspace
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_owner_cannot_message_colleague_opened_thread_in_own_workspace() -> None:
    """Workspace owner B targeting colleague A's thread inside B's workspace
    (``w.user_id == B``, ``thread_user_id == A``) is refused at send()."""
    from harness.agent.wire import TurnOrigin
    from src.server.services import agent_messages as svc

    colleague_row = {
        "thread_id": COLLEAGUE_THREAD,
        "user_id": OWNER_B,
        "thread_user_id": COLLEAGUE_A,
        "personal": True,
        "archived_at": None,
        "workspace_status": "active",
        "workspace_id": WS_B,
        "workspace_name": "WsB",
        "computer_id": "comp-1",
        "title": "Colleague thread",
    }
    sender_row = {
        **colleague_row,
        "thread_id": SENDER_THREAD,
        "thread_user_id": OWNER_B,
        "title": "Owner thread",
    }
    reads = {COLLEAGUE_THREAD: colleague_row, SENDER_THREAD: sender_row}
    enq = create_autospec(svc.db.enqueue_agent_message, return_value="written")
    with (
        patch.object(
            svc.db,
            "read_thread",
            create_autospec(svc.db.read_thread, side_effect=lambda tid: reads.get(tid)),
        ),
        patch.object(svc.db, "enqueue_agent_message", enq),
        patch.object(svc.db, "written", create_autospec(svc.db.written, return_value=None)),
    ):
        result = await svc.send(
            user_id=OWNER_B,
            sender_thread_id=SENDER_THREAD,
            run_id="r-1",
            origin=TurnOrigin("agent", "cli", thread_id=COLLEAGUE_THREAD),
            target_thread_id=COLLEAGUE_THREAD,
            text="hello",
            message_id="m-colleague-1",
        )

    assert result.refusal == "not_found"
    enq.assert_not_awaited()
    assert not is_agent_message_recipient_allowed(colleague_row, OWNER_B)
    assert is_agent_message_recipient_allowed(sender_row, OWNER_B)


@pytest.mark.asyncio
async def test_delivery_verdict_refuses_colleague_opened_thread() -> None:
    """Both ``agent_message_verdict`` and ``automation_stopped_verdict`` return
    ``NotOwed`` if the target thread belongs to a colleague."""
    from src.server.services.report_back import agent_message as rb
    from src.server.services.report_back.notify_turn import NotOwed

    colleague_row = {
        "thread_id": COLLEAGUE_THREAD,
        "user_id": OWNER_B,
        "thread_user_id": COLLEAGUE_A,
        "personal": True,
        "archived_at": None,
        "workspace_status": "active",
        "workspace_id": WS_B,
    }
    with patch.object(
        rb,
        "read_thread",
        create_autospec(rb.read_thread, return_value=colleague_row),
    ):
        msg_verdict = await rb.agent_message_verdict(
            {
                "conversation_thread_id": COLLEAGUE_THREAD,
                "payload": {
                    "sender_thread_id": SENDER_THREAD,
                    "sender_kind": "home",
                    "message_id": "m-1",
                    "text": "hi",
                },
            }
        )
        stop_verdict = await rb.automation_stopped_verdict(
            {
                "conversation_thread_id": COLLEAGUE_THREAD,
                "payload": {
                    "automation_id": "a-1",
                    "name": "Daily",
                    "reason": "max_failures",
                    "failures": 3,
                    "file_name": "daily.json",
                },
            }
        )

    assert isinstance(msg_verdict, NotOwed)
    assert isinstance(stop_verdict, NotOwed)


def test_receiver_sql_enforces_thread_owner_match() -> None:
    """SQL receiver guard requires ``COALESCE(t.user_id, w.user_id) = %(user)s``."""
    from src.server.database import agent_messages as db_mod

    assert "COALESCE(t.user_id, w.user_id) = %(user)s" in db_mod._RECEIVER_SQL


# ---------------------------------------------------------------------------
# §10.1 #4 Condition ③: channel-bound thread reply surface & share redaction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("platform", ["feishu:oc_123", "discord:ch_1", "weixin:wx_1"])
def test_agent_message_and_automation_stopped_do_not_inherit_external_channel_surface(
    platform: str,
) -> None:
    """Hidden turns opened by ``agent_message`` or ``automation_stopped`` on a
    channel-bound thread must NOT inherit the external channel reply surface
    or channel surface rules."""
    from src.server.handlers.chat.request_prep import (
        PriorThread,
        build_turn_context,
        surface_stamp,
        turn_surface,
    )
    from src.server.models.chat import (
        AgentMessageReport,
        AutomationStoppedReport,
        ChatRequest,
    )

    prior = PriorThread(attempt_platform=platform)
    agent_msg_req = ChatRequest(
        query_type="system",
        report_source=AgentMessageReport(
            kind="agent_message",
            thread_id=SENDER_THREAD,
            sender_kind="home",
            message_id="m-1",
            text="FYI update",
        ),
    )
    auto_stop_req = ChatRequest(
        query_type="system",
        report_source=AutomationStoppedReport(
            kind="automation_stopped",
            automation_id="a-1",
            name="Morning Brief",
            reason="max_failures",
            failures=3,
            file_name="morning.json",
        ),
    )

    for req in (agent_msg_req, auto_stop_req):
        assert is_in_app_only_notification(req) is True
        assert turn_surface(req, prior) is None
        assert surface_stamp(req, prior, inherits_rules=False) == {}
        ctx = build_turn_context(req, prior, user_profile=None)
        assert ctx.inherits_rules is False

    # Control: ordinary system notification (e.g. analyst report-back) keeps surface.
    plain_system = ChatRequest(query_type="system")
    assert is_in_app_only_notification(plain_system) is False
    assert turn_surface(plain_system, prior) == platform.split(":", 1)[0]


def test_build_graph_config_preserves_turn_origin_object() -> None:
    """``build_graph_config`` must store the ``TurnOrigin`` parameter under
    ``configurable[TURN_ORIGIN_KEY]`` without shadowing it with metadata dict."""
    from harness.agent.wire import TurnOrigin
    from src.server.handlers.chat.request_prep import build_graph_config
    from src.server.models.chat import ChatRequest
    from src.server.services.turn_origin import CONFIG_KEY as TURN_ORIGIN_KEY

    origin_obj = TurnOrigin(kind="automation", name="Nightly", saved_from="t-save")
    cfg = build_graph_config(
        thread_id="t-1",
        user_id=OWNER_B,
        workspace_id=WS_B,
        timezone_str="UTC",
        token_callback=None,
        request=ChatRequest(),
        effective_model="gpt-5",
        turn_origin=origin_obj,
    )
    assert cfg["configurable"][TURN_ORIGIN_KEY] is origin_obj


def test_share_redaction_covers_agent_message_and_automation_stopped() -> None:
    """Both strict share redaction (``StrictNoFilesShareRedactor``) and rich share
    redaction (``ShareRedaction``) redact ``agent_message`` and
    ``automation_stopped`` turns, steered reports, and ``message_agent`` calls."""
    from src.server.services.share_redaction import ShareRedaction

    agent_msg_source = {
        "kind": "agent_message",
        "thread_id": SENDER_THREAD,
        "workspace_id": WS_B,
        "workspace_name": "Secret Chips",
        "sender_kind": "workspace",
        "message_id": "m-secret",
        "text": "TOP SECRET INTER-AGENT BODY",
    }
    auto_stop_source = {
        "kind": "automation_stopped",
        "automation_id": "a-secret",
        "name": "Internal Earnings Job",
        "reason": "max_failures",
        "failures": 3,
        "file_name": "internal-earnings.json",
    }

    # 1. Rich share (allow_files=True)
    rich = ShareRedaction([])
    for src, body in (
        (agent_msg_source, "<system>from Secret Chips</system><agent_message>TOP SECRET</agent_message>"),
        (auto_stop_source, "<system>Internal Earnings Job stopped</system>"),
    ):
        q_content, q_meta = rich.query(
            {"type": "system", "content": body, "metadata": {"report_source": src}}
        )
        assert q_content == ""
        assert "report_source" not in q_meta
        steered = rich.event(
            "steering_delivered",
            {"count": 1, "messages": [{"content": "", "report_source": src, "timestamp": 1.0}]},
        )
        assert steered is not None
        assert "report_source" not in steered["messages"][0]

    # 2. Strict share (allow_files=False)
    stream = StrictNoFilesShareRedactor(thread_id="t-shared")
    for src, body in (
        (agent_msg_source, "<agent_message>TOP SECRET INTER-AGENT BODY</agent_message>"),
        (auto_stop_source, "<system>Internal Earnings Job stopped</system>"),
    ):
        rebuilt_user = stream._rebuild_user_message(
            {"query_type": "system", "content": body, "metadata": {"report_source": src}},
            turn_index=1,
        )
        assert rebuilt_user is not None
        assert rebuilt_user["content"] == ""
        assert "report_source" not in rebuilt_user["metadata"]

        rebuilt_steer = stream._rebuild_steering(
            {"messages": [{"content": body, "report_source": src, "timestamp": 1.0}]},
            turn_index=1,
        )
        assert rebuilt_steer is None

        # Also verify unknown/direct query_type="agent_message" / "automation_stopped"
        rebuilt_direct = stream._rebuild_user_message(
            {"query_type": src["kind"], "content": body, "metadata": {}},
            turn_index=2,
        )
        assert rebuilt_direct is not None
        assert rebuilt_direct["content"] == ""


# ---------------------------------------------------------------------------
# Item 4: conservative turn-source handling in unattended_fallback,
#         cos_verbatim, and purge_fence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["agent_message", "automation_stopped"])
def test_unattended_fallback_treats_new_turn_types_conservatively(kind: str) -> None:
    """``agent_message`` and ``automation_stopped`` are unattended notifications
    and NEVER treated as human channel chat turns even with a channel platform."""
    req_via_report_source = SimpleNamespace(
        query_type="system",
        platform="feishu",
        report_source={"kind": kind},
        origin=None,
    )
    req_via_query_type = SimpleNamespace(
        query_type=kind,
        platform="feishu",
        report_source=None,
        origin=None,
    )
    for req in (req_via_report_source, req_via_query_type):
        assert unattended_fallback.is_unattended_turn(req, from_service=True) is True
        assert (
            unattended_fallback.is_channel_chat_turn(req, service_token_verified=True)
            is False
        )


@pytest.mark.parametrize("kind", ["agent_message", "automation_stopped"])
def test_cos_verbatim_does_not_capture_new_notification_types_as_user_input(
    kind: str,
) -> None:
    """``capture_turn_verbatim_request`` returns ``None`` for ``agent_message``
    and ``automation_stopped`` so system/agent text is never forwarded as
    ``<user_verbatim_request>``."""
    raw_msgs = [{"role": "user", "content": "Confidential inter-agent note"}]
    req_by_source = SimpleNamespace(
        query_type="system",
        report_source={"kind": kind},
        wakeup=None,
        market_target=None,
        hitl_response=None,
        origin=None,
    )
    req_by_qtype = SimpleNamespace(
        query_type=kind,
        report_source=None,
        wakeup=None,
        market_target=None,
        hitl_response=None,
        origin=None,
    )
    assert (
        cos_verbatim.capture_turn_verbatim_request(
            request=req_by_source, raw_messages=raw_msgs, from_server=False
        )
        is None
    )
    assert (
        cos_verbatim.capture_turn_verbatim_request(
            request=req_by_qtype, raw_messages=raw_msgs, from_server=False
        )
        is None
    )


@pytest.mark.parametrize("query_type", ["system", "agent_message", "automation_stopped"])
def test_purge_fence_search_rows_blank_user_text_for_notification_types(
    query_type: str,
) -> None:
    """``build_guarded_search_rows`` uses ``is_notification_type`` by default
    so ``agent_message`` and ``automation_stopped`` never index as user_text."""
    from src.server.database.search.index import TurnSource
    from src.server.services.history.committed import CommittedTexts

    now = datetime.now(UTC)
    source = TurnSource(
        turn_index=1,
        response_id="resp-1",
        user_text="<agent_message>internal text</agent_message>",
        query_type=query_type,
        turn_at=now,
    )
    read = CommittedTexts(replies={"resp-1": "answer"}, unread=frozenset())
    rows, _ = purge_fence.build_guarded_search_rows(
        [source], read, None, lambda x: x or ""
    )
    assert len(rows) == 1
    assert rows[0].user_text == ""
    assert rows[0].answer_text == "answer"


# ---------------------------------------------------------------------------
# Item 5: §4 turn-source default branch confirmations
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["agent_message", "automation_stopped"])
async def test_turn_source_default_branches_are_conservative(kind: str) -> None:
    """Verify sharing, automation_thread_model, calendar_tools, and
    thread_model_dalton handle ``agent_message`` and ``automation_stopped``
    conservatively (web channel, no borrowed automation model, calendar
    refused, non-user origin preserved)."""
    # 1. sharing.resolve_turn_origin_channel -> "web" (never inherits "cos")
    req = SimpleNamespace(
        query_type="system",
        report_source={"kind": kind},
        origin=None,
        origin_home_thread_id=None,
        origin_dispatch_gen=None,
        retry_of_run_id=None,
        wakeup_id=None,
        wakeup=None,
        hitl_response=None,
    )
    channel = await resolve_turn_origin_channel(
        thread_id=SENDER_THREAD,
        request=req,
        is_internal_dispatch=True,
    )
    assert channel == "web"

    # 2. automation_thread_model._resolve_source_execution -> (None, "none")
    #    even when allow_running_fallback=True (never borrows unrelated automation)
    exec_row, src_label = await automation_thread_model._resolve_source_execution(
        req,
        thread_id=SENDER_THREAD,
        allow_running_fallback=True,
    )
    assert (exec_row, src_label) == (None, "none")

    # 3. calendar_tools._is_unattended_automation_turn -> True (refuses calendar)
    assert (
        calendar_tools._is_unattended_automation_turn(
            {"configurable": {"query_type": kind}}
        )
        is True
    )
    assert (
        calendar_tools._is_unattended_automation_turn(
            {"configurable": {"report_source": {"kind": kind}}}
        )
        is True
    )

    # 4. thread_model_dalton.resolve_retried_turn_origin -> preserves non-user origin
    origin_from_qtype = await thread_model_dalton.resolve_retried_turn_origin(
        SENDER_THREAD,
        {"metadata": {"query_type": kind}},
    )
    assert origin_from_qtype == kind
    origin_from_run_origin = await thread_model_dalton.resolve_retried_turn_origin(
        SENDER_THREAD,
        {"metadata": {"run_origin": "report"}},
    )
    assert origin_from_run_origin == "report"
