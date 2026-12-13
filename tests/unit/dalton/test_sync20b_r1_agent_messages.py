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
# §10.1 #4 Condition ①: main agent omits message_agent in both profiles and on colleague turns
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("profile", ["everflow", "core"])
def test_main_agent_omits_message_agent_in_both_profiles_and_colleague_turns(
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
) -> None:
    """Neither profile (everflow / core) binds ``message_agent`` on the main
    agent — not on owner turns and not on cross-user colleague turns."""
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
        # Owner turn: message_agent is NOT bound in either profile.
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
        assert "message_agent" not in owner_tools

        # Colleague turn in owner's workspace: message_agent is NOT bound.
        builder.build(
            sandbox=sandbox,
            mcp_registry=mcp_registry,
            llm=llm,
            thread_id="th-colleague-1",
            user_id=COLLEAGUE_A,
            owner_id=OWNER_B,
            workspace_owner_id=OWNER_B,
            own_data=True,
            store=store,
            project=project,
        )
        colleague_tools = {t.name for t in captured[-1]["tools"]}
        assert "message_agent" not in colleague_tools
    finally:
        dalton_settings._clear_dalton_config_caches()


def test_turn_origin_omits_message_agent_clause_when_own_data_false() -> None:
    """When ``agent_run.py`` passes ``own_data=False`` on a colleague turn,
    ``build_turn_context`` must omit the ``message_agent`` reports_back clause."""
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
    ):
        result = await svc.send(
            user_id=OWNER_B,
            role="analyst",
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
    now = datetime.now(UTC)
    source = SimpleNamespace(
        response_id="resp-1",
        turn_index=1,
        query_type=query_type,
        user_text="<agent_message>internal text</agent_message>",
        turn_at=now,
    )
    read = SimpleNamespace(texts={"resp-1": "answer"}, unread=set())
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
