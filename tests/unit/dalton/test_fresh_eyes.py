"""Unit tests for independent answers ("fresh eyes") step 2a backend core."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.tools import StructuredTool
import pytest

from harness.agent.claude_code.runtime import ClaudeTurn
from harness.agent.middleware.credit_gate import (
    CreditStopError,
    LeaseVerdict,
    current_credit_gate,
)
from src.dalton.budget import gate as budget_gate
from src.dalton.budget.lease import DaltonCreditLease
from src.dalton.fresh_eyes import attachments as fe_attachments
from src.dalton.fresh_eyes import prompt as fe_prompt
from src.dalton.fresh_eyes import router as fe_router
from src.dalton.fresh_eyes import runner as fe_runner
from src.dalton.fresh_eyes import store as fe_store
from src.dalton.fresh_eyes import stream as fe_stream
from src.dalton.fresh_eyes import tools as fe_tools
from src.dalton.mcp_gateway.research_client import ResearchHostClient
from src.dalton.research_source_access import DeclaredSource, SourceCatalog
from src.server.services.shared_workspaces.access import Access
from src.server.services.runs import restart_drain
from src.server.utils.api import get_current_user_id


class _CapturingChatModel(GenericFakeChatModel):
    """Captures the full message list and bound tool names sent on each invocation."""

    captured_messages: list[list[object]] = []
    captured_tool_names: list[list[str]] = []

    def bind_tools(self, tools, **kwargs):
        names = [getattr(t, "name", str(t)) for t in tools]
        self.captured_tool_names.append(names)
        return self

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        self.captured_messages.append(list(messages))
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])


class _ToolCallingThenFinalModel(GenericFakeChatModel):
    """First call emits a tool call, second call emits final text."""

    calls: int = 0

    def bind_tools(self, tools, **kwargs):
        return self

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls += 1
        if self.calls == 1:
            msg = AIMessage(
                content="",
                tool_calls=[{"id": "tc-1", "name": "dummy_tool", "args": {"q": "NVDA"}}],
            )
        else:
            msg = AIMessage(content="final answer")
        return ChatResult(generations=[ChatGeneration(message=msg)])


class _StreamingToolAndUsageModel(GenericFakeChatModel):
    """Streams a tool call on invocation 1, then final text with usage_metadata on invocation 2."""

    captured_calls: list[list[object]] = []

    def bind_tools(self, tools, **kwargs):
        return self

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        self.captured_calls.append(list(messages))
        if len(self.captured_calls) == 1:
            chunk = AIMessageChunk(
                content="",
                tool_calls=[{"id": "call-1", "name": "lookup_fact", "args": {"topic": "AAPL"}}],
            )
            yield ChatGenerationChunk(message=chunk)
        else:
            yield ChatGenerationChunk(message=AIMessageChunk(content="Final "))
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content="streamed answer",
                    usage_metadata={
                        "input_tokens": 12,
                        "output_tokens": 8,
                        "total_tokens": 20,
                    },
                    response_metadata={"model_name": "fake-model"},
                )
            )


class _FakeLockConn:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _make_app(user_id: str = "u-clicker") -> FastAPI:
    app = FastAPI()
    app.include_router(fe_router.router)
    app.dependency_overrides[get_current_user_id] = lambda: user_id
    return app


def test_maybe_build_local_run_gate_kind_default_and_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(budget_gate, "local_gate_enabled", lambda include_personal=False: True)
    tracker = object()

    default_gate = budget_gate.maybe_build_local_run_gate(
        "u-1", "run-1", tracker, model_name="m-1"
    )
    assert default_gate is not None
    assert default_gate.kind == "run"

    task_gate = budget_gate.maybe_build_local_run_gate(
        "u-1", "attempt-1", tracker, model_name="m-1", kind="task"
    )
    assert task_gate is not None
    assert task_gate.kind == "task"


@pytest.mark.asyncio
async def test_graph_receives_only_standalone_prompt_and_question_and_readonly_tools() -> None:
    sys_prompt = fe_prompt.build_fresh_eyes_system_prompt(
        locale="zh-CN",
        timezone_name="Asia/Shanghai",
        now=datetime(2026, 12, 23, 9, 30, 0, tzinfo=timezone.utc),
    )
    assert "请独立回答用户的问题，结论和分析角度由你自己决定。" in sys_prompt
    assert "用户语言：zh-CN" in sys_prompt
    assert "用户时区：Asia/Shanghai" in sys_prompt

    async def _dummy_quote(symbol: str) -> str:
        return f"quote:{symbol}"

    sample_tool = StructuredTool.from_function(
        coroutine=_dummy_quote,
        name="get_quote",
        description="Get quote",
    )

    model = _CapturingChatModel(messages=iter([AIMessage(content="ok")]))
    model.captured_messages = []
    model.captured_tool_names = []

    graph = fe_runner.build_fresh_eyes_graph(
        llm_client=model,
        system_prompt=sys_prompt,
        tools=[sample_tool],
        agent_config=SimpleNamespace(llm=SimpleNamespace(name="m"), input_modalities=None),
    )
    user_msg = await fe_attachments.build_user_message_with_attachments(
        "AAPL 估值如何？", (), user_id="u-owner"
    )
    await graph.ainvoke(
        {"messages": [user_msg]},
        config={"configurable": {"thread_id": "test-thread-1"}},
    )

    assert len(model.captured_messages) == 1
    sent = model.captured_messages[0]
    assert len(sent) == 2
    assert isinstance(sent[0], SystemMessage)
    assert sent[0].content == sys_prompt
    assert isinstance(sent[1], HumanMessage)
    assert sent[1].content == "AAPL 估值如何？"
    assert model.captured_tool_names == [["get_quote"]]


def test_direct_tools_real_financials_signature_and_no_write_tools() -> None:
    direct = fe_tools.build_direct_external_tools(agent_config=SimpleNamespace())
    by_name = {t.name: t for t in direct}
    assert "watch_market" not in by_name
    for forbidden in ("ExecuteCode", "WriteFile", "EditFile", "Task", "message_agent"):
        assert forbidden not in by_name

    fin_schema = by_name["get_financials"].args_schema.model_json_schema()
    props = fin_schema["properties"]
    assert "symbol" in props
    assert "ticker" not in props
    assert set(props["statement"]["enum"]) == {
        "overview",
        "income",
        "balance",
        "cashflow",
        "ratios",
        "segments",
    }
    assert set(props["period"]["enum"]) == {"annual", "quarter"}
    assert "overview" in by_name["get_financials"].description
    assert "yield_curve" in by_name["get_macro_data"].description

    macro_schema = by_name["get_macro_data"].args_schema.model_json_schema()
    assert set(macro_schema["properties"]["action"]["enum"]) == {
        "series",
        "yield_curve",
        "catalog",
    }


@pytest.mark.asyncio
async def test_gateway_tools_apply_defaults_when_optional_args_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.mcp_gateway import data_tools

    fin_spy = create_autospec(data_tools._fetch_financials_impl, return_value={"ok": True})
    macro_spy = create_autospec(data_tools._fetch_macro_data_impl, return_value={"ok": True})
    monkeypatch.setattr(data_tools, "_fetch_financials_impl", fin_spy)
    monkeypatch.setattr(data_tools, "_fetch_macro_data_impl", macro_spy)

    by_name = {t.name: t for t in fe_tools.build_direct_external_tools(agent_config=SimpleNamespace())}
    await by_name["get_financials"].ainvoke({"symbol": "AAPL"})
    await by_name["get_macro_data"].ainvoke({"action": "catalog"})
    await by_name["get_macro_data"].ainvoke({"action": "yield_curve"})

    fin_spy.assert_awaited_once_with(
        symbol="AAPL",
        statement="overview",
        period="quarter",
        limit=8,
    )
    assert macro_spy.await_count == 2
    macro_spy.assert_any_await(action="catalog", series_id=None, start_date=None, limit=60)
    macro_spy.assert_any_await(action="yield_curve", series_id=None, start_date=None, limit=60)


@pytest.mark.asyncio
async def test_research_host_tools_preserve_json_schema_enum_and_use_autospec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = SourceCatalog(
        sources=(
            DeclaredSource(source_id="src-public", default_external_readable=True),
            DeclaredSource(source_id="src-internal", default_external_readable=False),
            DeclaredSource(source_id="federated", default_external_readable=True),
        ),
        federated_aliases={},
    )
    monkeypatch.setattr(fe_tools, "has_explicit_research_host_url", lambda: True)
    monkeypatch.setattr(
        fe_tools,
        "get_dalton_research_host_base_url",
        lambda: "http://research-host.local",
    )
    monkeypatch.setattr(
        fe_tools,
        "resolve_source_catalog_async",
        create_autospec(fe_tools.resolve_source_catalog_async, return_value=catalog),
    )
    monkeypatch.setattr(
        fe_tools,
        "resolve_caller_tier",
        create_autospec(fe_tools.resolve_caller_tier, return_value="internal"),
    )

    schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "mode": {"type": "string", "enum": ["hybrid", "keyword"]},
        },
        "required": ["query"],
    }

    async def _fake_list(client, *, connector_id, user_id, quota_tier, timeout_s=5.0):
        return [{"name": "search", "description": "Search", "inputSchema": schema}]

    monkeypatch.setattr(
        fe_tools,
        "_fetch_connector_tools_list",
        create_autospec(fe_tools._fetch_connector_tools_list, side_effect=_fake_list),
    )

    mock_client = create_autospec(ResearchHostClient, instance=True)
    mock_client.call_tool.return_value = {"hits": []}

    wrapped = await fe_tools.build_research_host_external_tools(
        "u-internal", client=mock_client
    )
    assert [t.name for t in wrapped] == ["ext_src-public_search"]
    assert wrapped[0].args_schema == schema
    assert wrapped[0].args_schema["properties"]["mode"]["enum"] == ["hybrid", "keyword"]

    await wrapped[0].ainvoke({"query": "NVDA", "mode": "keyword"})
    mock_client.call_tool.assert_awaited_once_with(
        "src-public",
        "search",
        {"query": "NVDA", "mode": "keyword"},
        user_id="u-internal",
        tier="external",
        quota_user="u-internal",
        quota_tier="internal",
    )


def test_accumulated_output_separates_reasoning_from_text_and_ignores_signals() -> None:
    acc = fe_stream.AccumulatedOutput()
    acc.apply_sse('id: 1\nevent: reasoning_signal\ndata: {"status": "start"}\n\n')
    acc.apply_sse(
        'id: 2\nevent: message_chunk\ndata: {"content": "thinking...", "content_type": "reasoning"}\n\n'
    )
    acc.apply_sse('id: 3\nevent: reasoning_signal\ndata: {"status": "complete"}\n\n')
    acc.apply_sse(
        'id: 4\nevent: message_chunk\ndata: {"content": "答案正文", "content_type": "text"}\n\n'
    )
    assert acc.reply_text == "答案正文"
    assert acc.process_items == [{"type": "reasoning", "content": "thinking..."}]


@pytest.mark.asyncio
async def test_credit_gate_stops_before_second_model_call_via_real_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(budget_gate, "local_gate_enabled", lambda include_personal=False: True)
    call_count = 0

    class _Tracker:
        def get_per_call_records(self):
            return []

    gate = budget_gate.maybe_build_local_run_gate(
        "u-clicker", "attempt-2", _Tracker(), model_name="m-1", kind="task"
    )
    assert gate is not None
    assert isinstance(gate.lease, DaltonCreditLease)

    async def _fake_acquire(cur_usd: Decimal):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return LeaseVerdict(granted=True, ceiling_credits=100.0, ttl_seconds=60.0)
        return LeaseVerdict(
            granted=False,
            ceiling_credits=0.0,
            ttl_seconds=0.0,
            quota={"message": "今日个人额度已用尽"},
        )

    monkeypatch.setattr(
        gate.lease,
        "personal_api_spend_usd",
        lambda: Decimal("0") if call_count == 0 else Decimal("1.5"),
    )
    monkeypatch.setattr(gate.lease, "_acquire_personal_api", _fake_acquire)

    monkeypatch.setattr(
        budget_gate,
        "admission_info_for_client",
        lambda _client: SimpleNamespace(
            credential_scope="personal", billing_type="byok", priced=True
        ),
    )

    async def _dummy_tool(q: str) -> str:
        return f"res:{q}"

    tool = StructuredTool.from_function(coroutine=_dummy_tool, name="dummy_tool", description="d")
    model = _ToolCallingThenFinalModel(messages=iter([AIMessage(content="unused")]))
    graph = fe_runner.build_fresh_eyes_graph(
        llm_client=model,
        system_prompt="sys",
        tools=[tool],
        agent_config=SimpleNamespace(llm=SimpleNamespace(name="m"), input_modalities=None),
    )

    token = current_credit_gate.set(gate)
    try:
        user_msg = await fe_attachments.build_user_message_with_attachments(
            "hi", (), user_id="u-clicker"
        )
        with pytest.raises(CreditStopError, match="今日个人额度已用尽"):
            await graph.ainvoke(
                {"messages": [user_msg]},
                config={"configurable": {"thread_id": "test-thread-2"}},
            )
    finally:
        current_credit_gate.reset(token)

    assert model.calls == 1
    assert call_count == 2


@pytest.mark.parametrize("role_error", ["read_only_member", "outsider"])
def test_create_rejects_read_only_member_and_outsider_with_403(
    monkeypatch: pytest.MonkeyPatch,
    role_error: str,
) -> None:
    async def _deny_write(thread_id: str, user_id: str):
        raise HTTPException(status_code=403, detail=f"Forbidden ({role_error})")

    monkeypatch.setattr(
        fe_router,
        "_authorize_write",
        create_autospec(fe_router._authorize_write, side_effect=_deny_write),
    )
    client = TestClient(_make_app("u-viewer"))
    resp = client.post(
        "/api/v1/dalton/fresh-eyes",
        json={
            "parent_thread_id": str(uuid4()),
            "parent_response_id": str(uuid4()),
            "question": "Check thesis",
            "model_name": "gpt-4o",
        },
    )
    assert resp.status_code == 403


def test_create_and_retry_return_503_when_draining(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(restart_drain, "draining", lambda: True)
    client = TestClient(_make_app("u-owner"))
    r_create = client.post(
        "/api/v1/dalton/fresh-eyes",
        json={
            "parent_thread_id": str(uuid4()),
            "parent_response_id": str(uuid4()),
            "question": "Check",
            "model_name": "gpt-4o",
        },
    )
    assert r_create.status_code == 503
    r_retry = client.post(f"/api/v1/dalton/fresh-eyes/{uuid4()}/retry")
    assert r_retry.status_code == 503


@pytest.mark.asyncio
async def test_drain_signals_event_without_cancel_even_on_timeout_and_post_lock_drain_returns_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fe_router, "_LOCAL_RUNS", {})
    cancel_event = asyncio.Event()
    drain_flag = [False]
    saw_cancel_exception = False
    allow_exit = asyncio.Event()

    async def _stubborn() -> None:
        nonlocal saw_cancel_exception
        try:
            await allow_exit.wait()
        except asyncio.CancelledError:
            saw_cancel_exception = True
            raise

    task = asyncio.create_task(_stubborn())
    fe_router._LOCAL_RUNS[task] = (cancel_event, drain_flag)
    await fe_router.drain_local_tasks(timeout_s=0.05)

    assert drain_flag == [True]
    assert cancel_event.is_set() is True
    assert saw_cancel_exception is False
    assert task.done() is False
    allow_exit.set()
    await task

    draining_state = [False]
    monkeypatch.setattr(restart_drain, "draining", lambda: draining_state[0])
    lock_conn = _FakeLockConn()
    tid, rid, wid = str(uuid4()), str(uuid4()), str(uuid4())
    released: list[str] = []

    monkeypatch.setattr(
        fe_router,
        "_authorize_write",
        create_autospec(fe_router._authorize_write, return_value={"user_id": "u-owner"}),
    )
    monkeypatch.setattr(
        fe_store,
        "get_parent_turn",
        create_autospec(
            fe_store.get_parent_turn,
            return_value={
                "conversation_response_id": rid,
                "conversation_thread_id": tid,
                "turn_index": 0,
                "question": "Q",
                "attachments": [],
                "turn_model": "m",
                "workspace_id": wid,
                "thread_owner_id": "u-owner",
            },
        ),
    )
    monkeypatch.setattr(
        fe_runner,
        "resolve_fresh_eyes_config",
        create_autospec(
            fe_runner.resolve_fresh_eyes_config,
            return_value=SimpleNamespace(llm=SimpleNamespace(name="m"), llm_client=object()),
        ),
    )
    monkeypatch.setattr(
        fe_runner,
        "admit_fresh_eyes",
        create_autospec(fe_runner.admit_fresh_eyes, return_value=None),
    )
    monkeypatch.setattr(
        fe_router.pool,
        "open_session_connection",
        create_autospec(fe_router.pool.open_session_connection, return_value=lock_conn),
    )

    async def _lock_then_drain(conn, fid, *, namespace=fe_store.FRESH_EYES_LOCK_NAMESPACE):
        _ = namespace
        draining_state[0] = True
        return True

    async def _rel(conn, fid, *, namespace=fe_store.FRESH_EYES_LOCK_NAMESPACE):
        _ = namespace
        released.append(fid)

    monkeypatch.setattr(
        fe_store,
        "try_acquire_session_lock",
        create_autospec(fe_store.try_acquire_session_lock, side_effect=_lock_then_drain),
    )
    monkeypatch.setattr(
        fe_store,
        "release_session_lock",
        create_autospec(fe_store.release_session_lock, side_effect=_rel),
    )
    create_spy = create_autospec(fe_store.create_run)
    monkeypatch.setattr(fe_store, "create_run", create_spy)

    client = TestClient(_make_app("u-owner"))
    resp = client.post(
        "/api/v1/dalton/fresh-eyes",
        json={
            "parent_thread_id": tid,
            "parent_response_id": rid,
            "question": "Q",
            "model_name": "m",
        },
    )
    assert resp.status_code == 503
    create_spy.assert_not_called()
    assert len(released) == 1
    assert lock_conn.closed is True


def test_create_acquires_lock_before_insert_and_closes_on_spawn_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid, rid, wid = str(uuid4()), str(uuid4()), str(uuid4())
    order: list[str] = []
    lock_conn = _FakeLockConn()

    monkeypatch.setattr(restart_drain, "draining", lambda: False)
    monkeypatch.setattr(
        fe_router,
        "_authorize_write",
        create_autospec(fe_router._authorize_write, return_value={"user_id": "u-owner"}),
    )
    monkeypatch.setattr(
        fe_store,
        "get_parent_turn",
        create_autospec(
            fe_store.get_parent_turn,
            return_value={
                "conversation_response_id": rid,
                "conversation_thread_id": tid,
                "turn_index": 0,
                "question": "Q",
                "attachments": [],
                "turn_model": "m",
                "workspace_id": wid,
                "thread_owner_id": "u-owner",
            },
        ),
    )
    monkeypatch.setattr(
        fe_runner,
        "resolve_fresh_eyes_config",
        create_autospec(
            fe_runner.resolve_fresh_eyes_config,
            return_value=SimpleNamespace(llm=SimpleNamespace(name="m"), llm_client=object()),
        ),
    )
    monkeypatch.setattr(
        fe_runner,
        "admit_fresh_eyes",
        create_autospec(fe_runner.admit_fresh_eyes, return_value=None),
    )

    async def _open_conn():
        order.append("open_conn")
        return lock_conn

    async def _try_lock(conn, fid, *, namespace=fe_store.FRESH_EYES_LOCK_NAMESPACE):
        _ = namespace
        order.append("acquire_lock")
        return True

    async def _release_lock(conn, fid, *, namespace=fe_store.FRESH_EYES_LOCK_NAMESPACE):
        _ = namespace
        order.append("release_lock")

    async def _create_run(
        *,
        fresh_eyes_id,
        parent_thread_id,
        parent_response_id,
        parent_turn_index,
        user_id,
        question,
        question_modified,
        model_name,
        reasoning_effort,
        attempt_id,
        attachment_refs=None,
        conn=None,
    ):
        order.append("create_run")
        return {"fresh_eyes_id": fresh_eyes_id, "status": "in_progress"}

    def _boom_spawn(
        *,
        lock_conn,
        fresh_eyes_id,
        attempt_id,
        parent_thread_id,
        workspace_id,
        user_id,
        question,
        model_name,
        reasoning_effort,
        config,
        attachment_refs=(),
        claude_code_launcher=None,
    ):
        order.append("spawn")
        raise RuntimeError("spawn failed")

    monkeypatch.setattr(
        fe_router.pool,
        "open_session_connection",
        create_autospec(fe_router.pool.open_session_connection, side_effect=_open_conn),
    )
    monkeypatch.setattr(
        fe_store,
        "try_acquire_session_lock",
        create_autospec(fe_store.try_acquire_session_lock, side_effect=_try_lock),
    )
    monkeypatch.setattr(
        fe_store,
        "release_session_lock",
        create_autospec(fe_store.release_session_lock, side_effect=_release_lock),
    )
    monkeypatch.setattr(
        fe_store,
        "create_run",
        create_autospec(fe_store.create_run, side_effect=_create_run),
    )
    monkeypatch.setattr(
        fe_router,
        "_spawn_attempt_task",
        create_autospec(fe_router._spawn_attempt_task, side_effect=_boom_spawn),
    )

    client = TestClient(_make_app("u-owner"), raise_server_exceptions=False)
    resp = client.post(
        "/api/v1/dalton/fresh-eyes",
        json={
            "parent_thread_id": tid,
            "parent_response_id": rid,
            "question": "Q",
            "model_name": "m",
        },
    )
    assert resp.status_code == 500
    assert order == ["open_conn", "acquire_lock", "create_run", "spawn", "release_lock"]
    assert lock_conn.closed is True


def test_options_and_attachment_boundaries_and_claude_code_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid, rid = str(uuid4()), str(uuid4())
    parent_atts = [
        {"name": "chart.png", "mime_type": "image/png", "size": 1024, "object_key": "k/img.png"},
        {"name": "small.pdf", "mime_type": "application/pdf", "size": 2048, "object_key": "k/s.pdf"},
        {"name": "huge.pdf", "mime_type": "application/pdf", "size": 11 * 1024 * 1024, "object_key": "k/h.pdf"},
        {"name": "notes.md", "mime_type": "text/markdown", "size": 512, "object_key": "k/n.md"},
        {"name": "archive.bin", "mime_type": "application/octet-stream", "size": 256, "object_key": "k/a.bin"},
        {"name": "dump.csv", "mime_type": "text/csv", "size": 600 * 1024, "object_key": "k/d.csv"},
    ]
    monkeypatch.setattr(restart_drain, "draining", lambda: False)
    monkeypatch.setattr(
        fe_router,
        "_authorize_read",
        create_autospec(fe_router._authorize_read, return_value=Access("u-owner")),
    )
    monkeypatch.setattr(
        fe_router,
        "_authorize_write",
        create_autospec(fe_router._authorize_write, return_value={"user_id": "u-owner"}),
    )
    monkeypatch.setattr(
        fe_store,
        "get_parent_turn",
        create_autospec(
            fe_store.get_parent_turn,
            return_value={
                "conversation_response_id": rid,
                "conversation_thread_id": tid,
                "turn_index": 0,
                "question": "Original question",
                "attachments": parent_atts,
                "turn_model": "model-main",
                "workspace_id": str(uuid4()),
                "thread_owner_id": "u-owner",
            },
        ),
    )
    monkeypatch.setattr(fe_runner, "is_fresh_eyes_claude_code_available", lambda: False)

    client = TestClient(_make_app("u-owner"))
    opts = client.get(
        "/api/v1/dalton/fresh-eyes/options",
        params={"parent_thread_id": tid, "parent_response_id": rid},
    )
    assert opts.status_code == 200
    payload = opts.json()
    assert payload["question"] == "Original question"
    assert payload["turn_model"] == "model-main"
    assert payload["claude_code_available"] is False
    assert [a["kind"] for a in payload["attachments"]] == [
        "image",
        "pdf",
        "unsupported",
        "text",
        "unsupported",
        "unsupported",
    ]

    # Forged / out-of-range attachment index rejected with 400
    resolve_mock = create_autospec(
        fe_runner.resolve_fresh_eyes_config,
        return_value=SimpleNamespace(
            llm=SimpleNamespace(name="text-only"), llm_client=object(), input_modalities=["text"]
        ),
    )
    monkeypatch.setattr(fe_runner, "resolve_fresh_eyes_config", resolve_mock)
    r_oob = client.post(
        "/api/v1/dalton/fresh-eyes",
        json={
            "parent_thread_id": tid,
            "parent_response_id": rid,
            "question": "Original question",
            "model_name": "text-only",
            "attachment_indexes": [99],
        },
    )
    assert r_oob.status_code == 400

    # Oversized PDF rejected with 400 naming file
    r_huge = client.post(
        "/api/v1/dalton/fresh-eyes",
        json={
            "parent_thread_id": tid,
            "parent_response_id": rid,
            "question": "Original question",
            "model_name": "text-only",
            "attachment_indexes": [2],
        },
    )
    assert r_huge.status_code == 400
    assert "huge.pdf" in r_huge.json()["detail"]

    # Image selected on text-only model rejected with 400 naming file
    r_no_img = client.post(
        "/api/v1/dalton/fresh-eyes",
        json={
            "parent_thread_id": tid,
            "parent_response_id": rid,
            "question": "Original question",
            "model_name": "text-only",
            "attachment_indexes": [0],
        },
    )
    assert r_no_img.status_code == 400
    assert "chart.png" in r_no_img.json()["detail"]

    # Claude Code unavailable returns clear 400
    resolve_mock.side_effect = HTTPException(
        status_code=400,
        detail="当前部署不支持在独立回答中使用 Claude Code 模型",
    )
    resp_cc = client.post(
        "/api/v1/dalton/fresh-eyes",
        json={
            "parent_thread_id": tid,
            "parent_response_id": rid,
            "question": "Original question",
            "model_name": "claude-code-sonnet",
        },
    )
    assert resp_cc.status_code == 400
    assert "Claude Code" in resp_cc.json()["detail"]


@pytest.mark.asyncio
async def test_text_and_native_attachment_message_assembly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blobs = {
        "k/n.md": b"# Research Note\nKey figure: 42",
        "k/img.png": b"\x89PNG\r\n\x1a\nfake",
    }

    def _fake_get_bytes(key: str) -> bytes | None:
        return blobs.get(key)

    monkeypatch.setattr(
        fe_attachments,
        "get_bytes",
        create_autospec(fe_attachments.get_bytes, side_effect=_fake_get_bytes),
    )
    msg = await fe_attachments.build_user_message_with_attachments(
        "Summarize these",
        [
            {"index": 0, "name": "notes.md", "mime_type": "text/markdown", "size": 30, "kind": "text", "object_key": "k/n.md"},
            {"index": 1, "name": "chart.png", "mime_type": "image/png", "size": 12, "kind": "image", "object_key": "k/img.png"},
        ],
        user_id="u-owner",
    )
    assert isinstance(msg["content"], list)
    assert any(b.get("type") == "image_url" for b in msg["content"])
    text_blob = "\n".join(b.get("text", "") for b in msg["content"] if b.get("type") == "text")
    assert "Key figure: 42" in text_blob
    assert "Summarize these" in text_blob


def test_stream_immediately_after_create_is_not_marked_interrupted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fid, aid, tid = str(uuid4()), str(uuid4()), str(uuid4())
    row = {
        "fresh_eyes_id": fid,
        "parent_thread_id": tid,
        "current_attempt_id": aid,
        "status": "in_progress",
        "reply_text": "",
    }
    monkeypatch.setattr(fe_store, "get_run", create_autospec(fe_store.get_run, return_value=row))
    monkeypatch.setattr(
        fe_router,
        "_authorize_read",
        create_autospec(fe_router._authorize_read, return_value=Access("u-owner")),
    )
    monkeypatch.setattr(
        fe_store,
        "is_advisory_lock_held",
        create_autospec(fe_store.is_advisory_lock_held, return_value=True),
    )
    mark_mock = create_autospec(fe_store.mark_interrupted)
    monkeypatch.setattr(fe_store, "mark_interrupted", mark_mock)

    async def _fake_redis_stream(stream_key, *, terminal_check, last_event_id=None, close_event=None):
        assert await terminal_check() is False
        yield 'id: 1\nevent: message_chunk\ndata: {"content": "hello", "content_type": "text"}\n\n'
        yield 'event: run_end\ndata: {"status": "completed"}\n\n'

    monkeypatch.setattr(fe_router, "_stream_from_redis_log", _fake_redis_stream)

    client = TestClient(_make_app("u-owner"))
    resp = client.get(f"/api/v1/dalton/fresh-eyes/{fid}/stream")
    assert resp.status_code == 200
    assert "hello" in resp.text
    assert "event: run_end" in resp.text
    mark_mock.assert_not_called()


def test_stream_disconnects_when_read_access_revoked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fid, aid, tid = str(uuid4()), str(uuid4()), str(uuid4())
    row = {
        "fresh_eyes_id": fid,
        "parent_thread_id": tid,
        "current_attempt_id": aid,
        "status": "in_progress",
        "reply_text": "",
    }
    monkeypatch.setattr(fe_store, "get_run", create_autospec(fe_store.get_run, return_value=row))
    monkeypatch.setattr(
        fe_router,
        "_authorize_read",
        create_autospec(fe_router._authorize_read, return_value=None),
    )
    monkeypatch.setattr(
        fe_store,
        "is_advisory_lock_held",
        create_autospec(fe_store.is_advisory_lock_held, return_value=True),
    )

    checks = 0

    class _RevokingRechecker:
        def __init__(self, thread_id: str, user_id: str, access: Any):
            pass

        async def ok(self, *, force: bool = False) -> bool:
            nonlocal checks
            checks += 1
            return checks == 1

    monkeypatch.setattr(fe_router, "_AccessRechecker", _RevokingRechecker)

    async def _fake_redis_stream(stream_key, *, terminal_check, last_event_id=None, close_event=None):
        yield 'id: 1\nevent: message_chunk\ndata: {"content": "first", "content_type": "text"}\n\n'
        yield 'id: 2\nevent: message_chunk\ndata: {"content": "secret-after-revoke", "content_type": "text"}\n\n'

    monkeypatch.setattr(fe_router, "_stream_from_redis_log", _fake_redis_stream)

    client = TestClient(_make_app("u-viewer"))
    resp = client.get(f"/api/v1/dalton/fresh-eyes/{fid}/stream")
    assert resp.status_code == 200
    assert "first" in resp.text
    assert "secret-after-revoke" not in resp.text


@pytest.mark.asyncio
async def test_runner_stop_wins_adopted_status_and_persists_usage_before_lease_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    lock_conn = _FakeLockConn()
    run_end_payloads: list[dict[str, Any]] = []

    monkeypatch.setattr(
        fe_store,
        "release_session_lock",
        create_autospec(fe_store.release_session_lock, return_value=None),
    )
    monkeypatch.setattr(
        fe_store,
        "is_cancel_requested",
        create_autospec(fe_store.is_cancel_requested, return_value=False),
    )
    monkeypatch.setattr(
        fe_runner,
        "get_shared_pubsub_client",
        create_autospec(fe_runner.get_shared_pubsub_client, return_value=None),
    )
    monkeypatch.setattr(
        fe_runner,
        "resolve_user_locale",
        create_autospec(fe_runner.resolve_user_locale, return_value="zh-CN"),
    )
    monkeypatch.setattr(
        fe_runner,
        "resolve_user_timezone_name",
        create_autospec(fe_runner.resolve_user_timezone_name, return_value=("UTC", "default")),
    )
    monkeypatch.setattr(
        fe_runner,
        "apply_fetch_override",
        create_autospec(fe_runner.apply_fetch_override, return_value=None),
    )
    monkeypatch.setattr(
        fe_runner,
        "build_fresh_eyes_graph",
        create_autospec(fe_runner.build_fresh_eyes_graph, return_value=object()),
    )

    class _FakeGate:
        async def start(self):
            events.append("gate_start")

        async def aclose(self):
            events.append("gate_close")

    monkeypatch.setattr(
        fe_runner,
        "maybe_build_local_run_gate",
        create_autospec(fe_runner.maybe_build_local_run_gate, return_value=_FakeGate()),
    )

    async def _fake_stream_workflow(self, graph, input_state, config):
        if self.token_callback is not None and hasattr(self.token_callback, "get_per_call_records"):
            pass
        yield 'id: 1\nevent: message_chunk\ndata: {"content": "正文", "content_type": "text"}\n\n'
        await asyncio.sleep(0)

    monkeypatch.setattr(fe_runner.RunSSEProducer, "stream_workflow", _fake_stream_workflow)

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _fake_tracked_calls(thread_id, write):
        class _T:
            def get_per_call_records(self):
                return [{"model": "m", "input_tokens": 5, "output_tokens": 3}]

        t = _T()
        try:
            yield t
        finally:
            await write(t.get_per_call_records(), "completed")

    monkeypatch.setattr(fe_runner, "tracked_calls", _fake_tracked_calls)

    async def _fake_persist_usage(**kwargs):
        events.append("persist_usage")
        return {"total_credits": 0.5}

    monkeypatch.setattr(fe_runner, "_persist_attempt_usage", _fake_persist_usage)

    async def _fake_append_frame(aid, frame, *, quota):
        raise RuntimeError("quota hit")

    monkeypatch.setattr(fe_stream, "append_frame", _fake_append_frame)

    async def _fake_run_end(aid, payload, **kw):
        run_end_payloads.append(dict(payload))

    monkeypatch.setattr(fe_stream, "append_run_end_event", _fake_run_end)

    # Simulate DB returning 'cancelled' because cancel_requested_at was already set.
    async def _fake_finalize(
        fresh_eyes_id,
        attempt_id,
        *,
        status,
        reply_text,
        process_items,
        sources,
        error=None,
        usage=None,
        conn=None,
    ):
        events.append("finalize_row")
        assert status == "completed"
        assert reply_text == "正文"
        return {"fresh_eyes_id": fresh_eyes_id, "status": "cancelled", "error": None}

    monkeypatch.setattr(
        fe_runner,
        "build_fresh_eyes_tools",
        create_autospec(fe_runner.build_fresh_eyes_tools, return_value=[]),
    )
    monkeypatch.setattr(
        fe_store,
        "finalize_attempt",
        create_autospec(fe_store.finalize_attempt, side_effect=_fake_finalize),
    )

    result = await fe_runner.run_fresh_eyes_attempt(
        lock_conn=lock_conn,
        fresh_eyes_id=str(uuid4()),
        attempt_id=str(uuid4()),
        parent_thread_id=str(uuid4()),
        workspace_id=str(uuid4()),
        user_id="u-clicker",
        question="test",
        model_name="m",
        reasoning_effort=None,
        config=SimpleNamespace(llm=SimpleNamespace(name="m"), llm_client=object()),
    )

    assert events.index("persist_usage") < events.index("gate_close")
    assert result is not None and result["status"] == "cancelled"
    assert len(run_end_payloads) == 1
    assert run_end_payloads[0]["status"] == "cancelled"
    assert lock_conn.closed is True
    assert json.dumps(run_end_payloads[0])


@pytest.mark.asyncio
async def test_real_path_streaming_model_and_tool_roundtrip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real run_fresh_eyes_attempt -> RunSSEProducer.stream_workflow -> create_agent path."""
    lock_conn = _FakeLockConn()
    streamed_frames: list[str] = []
    run_end_payloads: list[dict[str, Any]] = []
    usage_writes: list[dict[str, Any]] = []
    finalized_rows: list[dict[str, Any]] = []

    monkeypatch.setattr(
        fe_store,
        "release_session_lock",
        create_autospec(fe_store.release_session_lock, return_value=None),
    )
    monkeypatch.setattr(
        fe_store,
        "is_cancel_requested",
        create_autospec(fe_store.is_cancel_requested, return_value=False),
    )
    monkeypatch.setattr(
        fe_runner,
        "get_shared_pubsub_client",
        create_autospec(fe_runner.get_shared_pubsub_client, return_value=None),
    )
    monkeypatch.setattr(
        fe_runner,
        "resolve_user_locale",
        create_autospec(fe_runner.resolve_user_locale, return_value="zh-CN"),
    )
    monkeypatch.setattr(
        fe_runner,
        "resolve_user_timezone_name",
        create_autospec(fe_runner.resolve_user_timezone_name, return_value=("UTC", "default")),
    )
    monkeypatch.setattr(
        fe_runner,
        "apply_fetch_override",
        create_autospec(fe_runner.apply_fetch_override, return_value=None),
    )
    monkeypatch.setattr(
        fe_runner,
        "maybe_build_local_run_gate",
        create_autospec(fe_runner.maybe_build_local_run_gate, return_value=None),
    )

    async def _append_frame(attempt_id, sse_frame, *, quota):
        streamed_frames.append(sse_frame)

    async def _append_run_end(attempt_id, payload, **kw):
        run_end_payloads.append(dict(payload))

    monkeypatch.setattr(
        fe_stream,
        "append_frame",
        create_autospec(fe_stream.append_frame, side_effect=_append_frame),
    )
    monkeypatch.setattr(
        fe_stream,
        "append_run_end_event",
        create_autospec(fe_stream.append_run_end_event, side_effect=_append_run_end),
    )

    async def _record_usage(
        *, attempt_id, parent_thread_id, workspace_id, user_id, records, status
    ):
        usage_writes.append({"attempt_id": attempt_id, "records": list(records), "status": status})
        return {"token_usage": records}

    monkeypatch.setattr(
        fe_runner,
        "_persist_attempt_usage",
        create_autospec(fe_runner._persist_attempt_usage, side_effect=_record_usage),
    )

    async def _fake_finalize(
        fresh_eyes_id,
        attempt_id,
        *,
        status,
        reply_text,
        process_items,
        sources,
        error=None,
        usage=None,
        conn=None,
    ):
        row = {
            "fresh_eyes_id": fresh_eyes_id,
            "current_attempt_id": attempt_id,
            "status": status,
            "reply_text": reply_text,
            "process_items": process_items,
            "sources": sources,
            "error": error,
            "usage": usage,
        }
        finalized_rows.append(row)
        return row

    monkeypatch.setattr(
        fe_store,
        "finalize_attempt",
        create_autospec(fe_store.finalize_attempt, side_effect=_fake_finalize),
    )

    async def _lookup_fact(topic: str) -> str:
        return f"fact:{topic}"

    fake_tool = StructuredTool.from_function(
        coroutine=_lookup_fact,
        name="lookup_fact",
        description="Lookup fact",
    )
    monkeypatch.setattr(
        fe_runner,
        "build_fresh_eyes_tools",
        create_autospec(fe_runner.build_fresh_eyes_tools, return_value=[fake_tool]),
    )
    model = _StreamingToolAndUsageModel(messages=iter([AIMessage(content="unused")]))
    model.captured_calls = []

    await fe_runner.run_fresh_eyes_attempt(
        lock_conn=lock_conn,
        fresh_eyes_id=str(uuid4()),
        attempt_id=str(uuid4()),
        parent_thread_id=str(uuid4()),
        workspace_id=str(uuid4()),
        user_id="u-clicker",
        question="AAPL 最近如何？",
        model_name="fake-model",
        reasoning_effort=None,
        config=SimpleNamespace(llm=SimpleNamespace(name="fake-model"), llm_client=model, input_modalities=None),
    )

    assert len(finalized_rows) == 1
    assert finalized_rows[0]["status"] == "completed"
    assert finalized_rows[0]["reply_text"] == "Final streamed answer"
    assert len(run_end_payloads) == 1
    assert run_end_payloads[0]["status"] == "completed"
    assert not any(f.startswith("event: error\n") or "\nevent: error\n" in f for f in streamed_frames)
    assert len(usage_writes) == 1
    assert len(usage_writes[0]["records"]) == 1
    assert len(model.captured_calls) == 2
    second_input = model.captured_calls[1]
    assert len(second_input) == 4
    assert isinstance(second_input[0], SystemMessage)
    assert isinstance(second_input[1], HumanMessage)
    assert second_input[1].content == "AAPL 最近如何？"
    assert isinstance(second_input[2], AIMessage)
    assert isinstance(second_input[3], ToolMessage)
    assert second_input[3].content == "fact:AAPL"
    assert lock_conn.closed is True


@pytest.mark.asyncio
async def test_forward_reply_uses_fresh_eyes_text_and_respects_restrictions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.channels import forward_reply as fr

    tid, rid, fid = str(uuid4()), str(uuid4()), str(uuid4())
    sent_bodies: list[dict[str, Any]] = []

    monkeypatch.setattr(fr, "require_channel_platform_capability", lambda _p: None)
    monkeypatch.setattr(fr, "reject_company_system_auth", lambda _u: None)
    monkeypatch.setattr(
        fr,
        "get_thread_auth_meta",
        create_autospec(fr.get_thread_auth_meta, return_value={"user_id": "u-1", "workspace_id": "ws-1"}),
    )
    monkeypatch.setattr(
        fr,
        "thread_access",
        create_autospec(fr.thread_access, return_value=SimpleNamespace(owner_id="u-1", shared=None)),
    )
    monkeypatch.setattr(
        fr,
        "get_settled_attempt_for_response",
        create_autospec(fr.get_settled_attempt_for_response, return_value={"status": "completed"}),
    )
    monkeypatch.setattr(fr, "is_run_row_outbound_blocked", lambda _row: False)
    monkeypatch.setattr(
        fr,
        "check_personal_thread_send_allowed",
        create_autospec(fr.check_personal_thread_send_allowed, return_value=(True, None)),
    )
    monkeypatch.setattr(
        fr,
        "get_user_channel_apps",
        create_autospec(fr.get_user_channel_apps, return_value={"feishu": {"agent_messages": {"enabled": True}}}),
    )
    monkeypatch.setattr(fr, "is_proactive_target_allowed_in_settings", lambda *a: (True, None))

    async def _fake_gateway(method, path, *, user_id, timeout, body):
        sent_bodies.append(dict(body))
        return {"status": "sent", "code": None}

    monkeypatch.setattr(
        fr,
        "gateway_call",
        create_autospec(fr.gateway_call, side_effect=_fake_gateway),
    )

    get_run_mock = create_autospec(
        fe_store.get_run,
        return_value={
            "fresh_eyes_id": fid,
            "parent_thread_id": tid,
            "parent_response_id": rid,
            "status": "completed",
            "reply_text": "独立回答正文",
        },
    )
    monkeypatch.setattr(fe_store, "get_run", get_run_mock)

    code, payload = await fr.forward_reply_to_dm(
        user_id="u-1",
        thread_id=tid,
        response_id=rid,
        platform="feishu",
        request_id=str(uuid4()),
        fresh_eyes_id=fid,
    )
    assert code == 200
    assert payload["status"] == "sent"
    assert sent_bodies[0]["text"] == "独立回答正文"

    # Non-completed fresh eyes rejected with 409
    get_run_mock.return_value = {
        "fresh_eyes_id": fid,
        "parent_thread_id": tid,
        "parent_response_id": rid,
        "status": "error",
        "reply_text": "partial",
    }
    code_err, payload_err = await fr.forward_reply_to_dm(
        user_id="u-1",
        thread_id=tid,
        response_id=rid,
        platform="feishu",
        request_id=str(uuid4()),
        fresh_eyes_id=fid,
    )
    assert code_err == 409
    assert payload_err["code"] == "fresh_eyes_not_completed"

    # Wrong parent rejected with 404
    get_run_mock.return_value = {
        "fresh_eyes_id": fid,
        "parent_thread_id": str(uuid4()),
        "parent_response_id": rid,
        "status": "completed",
        "reply_text": "x",
    }
    code_wrong, payload_wrong = await fr.forward_reply_to_dm(
        user_id="u-1",
        thread_id=tid,
        response_id=rid,
        platform="feishu",
        request_id=str(uuid4()),
        fresh_eyes_id=fid,
    )
    assert code_wrong == 404
    assert payload_wrong["code"] == "fresh_eyes_not_found"

    # Restricted thread (colleague outbound blocked) still blocked even with fresh_eyes_id
    monkeypatch.setattr(fr, "is_run_row_outbound_blocked", lambda _row: True)
    code_blk, payload_blk = await fr.forward_reply_to_dm(
        user_id="u-1",
        thread_id=tid,
        response_id=rid,
        platform="feishu",
        request_id=str(uuid4()),
        fresh_eyes_id=fid,
    )
    assert code_blk == 403
    assert payload_blk["code"] == "colleague_outbound_blocked"


@pytest.mark.asyncio
async def test_upload_is_read_under_the_turn_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    refs = fe_attachments.resolve_selected_attachments(
        [{"name": "n.md", "mime_type": "text/markdown", "size": 4, "attachment_id": "att-1"}],
        [0],
        effective_model="text-only",
        config=SimpleNamespace(input_modalities=["text"]),
        sender_id="u-sender",
    )
    find = create_autospec(
        fe_attachments.chat_att_db.find_for_turn, return_value=[{"has_content": False, "object_key": "k"}]
    )
    monkeypatch.setattr(fe_attachments.chat_att_db, "find_for_turn", find)
    monkeypatch.setattr(
        fe_attachments,
        "get_bytes",
        create_autospec(fe_attachments.get_bytes, return_value=b"body"),
    )
    msg = await fe_attachments.build_user_message_with_attachments("q", refs, user_id="u-colleague")
    assert "body" in msg["content"]
    find.assert_awaited_once_with(["att-1"], "u-sender")


def test_router_imports_without_claude_agent_sdk() -> None:
    import subprocess
    import sys

    code = (
        "import sys; sys.modules['claude_agent_sdk'] = None; "
        "import src.dalton.fresh_eyes.router; print('OK')"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "OK" in res.stdout


@pytest.mark.parametrize("query_type", ["system", "wakeup", "unknown_pack_type"])
def test_options_and_create_reject_notification_and_unknown_turns(
    monkeypatch: pytest.MonkeyPatch,
    query_type: str,
) -> None:
    tid, rid = str(uuid4()), str(uuid4())
    monkeypatch.setattr(restart_drain, "draining", lambda: False)
    monkeypatch.setattr(
        fe_router,
        "_authorize_read",
        create_autospec(fe_router._authorize_read, return_value=Access("u-owner")),
    )
    monkeypatch.setattr(
        fe_router,
        "_authorize_write",
        create_autospec(fe_router._authorize_write, return_value={"user_id": "u-owner"}),
    )
    monkeypatch.setattr(
        fe_router,
        "check_thread_not_purging_fast",
        create_autospec(fe_router.check_thread_not_purging_fast, return_value=None),
    )
    monkeypatch.setattr(
        fe_store,
        "get_parent_turn",
        create_autospec(
            fe_store.get_parent_turn,
            return_value={
                "conversation_response_id": rid,
                "conversation_thread_id": tid,
                "turn_index": 0,
                "sender_id": "u-owner",
                "query_type": query_type,
                "question": "SECRET INTERNAL NOTIFICATION",
                "attachments": [],
                "turn_model": "model-main",
                "workspace_id": str(uuid4()),
                "thread_owner_id": "u-owner",
            },
        ),
    )
    client = TestClient(_make_app("u-owner"))
    r_opts = client.get(
        "/api/v1/dalton/fresh-eyes/options",
        params={"parent_thread_id": tid, "parent_response_id": rid},
    )
    assert r_opts.status_code == 400
    assert "SECRET INTERNAL NOTIFICATION" not in r_opts.text

    r_create = client.post(
        "/api/v1/dalton/fresh-eyes",
        json={
            "parent_thread_id": tid,
            "parent_response_id": rid,
            "question": "try anyway",
            "model_name": "model-main",
        },
    )
    assert r_create.status_code == 400
    assert r_create.json()["detail"] == r_opts.json()["detail"]


@pytest.mark.asyncio
async def test_turn_model_uses_reply_model_fields_and_public_row_strips_internal_refs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid, rid = str(uuid4()), str(uuid4())
    raw_row = {
        "conversation_response_id": rid,
        "conversation_thread_id": tid,
        "turn_index": 1,
        "sender_id": "u-sender",
        "query_type": "follow_up",
        "question": "Q",
        "response_metadata": {"reply_model": {"id": "gpt-5", "effort": "high"}},
        "query_metadata": {"llm_model": "fallback-model", "attachments": []},
        "workspace_id": str(uuid4()),
        "thread_owner_id": "u-owner",
    }
    monkeypatch.setattr(
        fe_store,
        "_fetch_one",
        create_autospec(fe_store._fetch_one, return_value=raw_row),
    )
    turn = await fe_store.get_parent_turn(tid, rid)
    assert turn is not None
    assert turn["turn_model"] == "gpt-5"

    pub = fe_store._serialize_row(
        {
            "fresh_eyes_id": str(uuid4()),
            "parent_thread_id": tid,
            "parent_response_id": rid,
            "current_attempt_id": str(uuid4()),
            "attachment_refs": [
                {
                    "index": 0,
                    "name": "a.md",
                    "mime_type": "text/markdown",
                    "size": 10,
                    "kind": "text",
                    "object_key": "private/secret",
                    "attachment_id": "att-1",
                    "upload_id": "up-1",
                    "sender_id": "u-sender",
                }
            ],
        }
    )
    assert pub is not None
    assert pub["attachment_refs"] == [
        {"index": 0, "name": "a.md", "mime_type": "text/markdown", "size": 10, "kind": "text"}
    ]


@pytest.mark.asyncio
async def test_attachment_sender_fail_closed_upload_id_utf8_and_image_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Image classification defers format transcoding/rejection to byte inspection
    # (usable_image + MultimodalStripMiddleware), so gif/bmp/svg enter as "image"
    # and undecodable bytes are refused later when read.
    assert fe_attachments.classify_attachment(
        {"name": "anim.gif", "mime_type": "image/gif", "size": 10, "object_key": "k"}, 0
    )["kind"] == "image"
    assert fe_attachments.classify_attachment(
        {"name": "pic.bmp", "mime_type": "image/bmp", "size": 10, "object_key": "k"}, 0
    )["kind"] == "image"

    # upload_id classified as supported when ready
    assert fe_attachments.classify_attachment(
        {"name": "doc.md", "mime_type": "text/markdown", "size": 10, "upload_id": "up-1"}, 0
    )["kind"] == "text"

    # attachment_id lookup miss does NOT fall back to object_key
    find_empty = create_autospec(fe_attachments.chat_att_db.find_for_turn, return_value=[])
    get_bytes_spy = create_autospec(fe_attachments.get_bytes, return_value=b"leaked")
    monkeypatch.setattr(fe_attachments.chat_att_db, "find_for_turn", find_empty)
    monkeypatch.setattr(fe_attachments, "get_bytes", get_bytes_spy)
    with pytest.raises(HTTPException) as exc_info:
        await fe_attachments.build_user_message_with_attachments(
            "q",
            [
                {
                    "index": 0,
                    "name": "n.md",
                    "mime_type": "text/markdown",
                    "size": 6,
                    "kind": "text",
                    "attachment_id": "att-missing",
                    "object_key": "secret/fallback",
                    "sender_id": "u-sender",
                }
            ],
            user_id="u-other",
        )
    assert exc_info.value.status_code == 400
    get_bytes_spy.assert_not_called()

    # Dalton upload_id loaded strictly under sender_id
    monkeypatch.setattr(
        fe_attachments.chat_uploads_db,
        "get_upload",
        create_autospec(
            fe_attachments.chat_uploads_db.get_upload,
            return_value={
                "upload_id": "up-1",
                "user_id": "u-sender",
                "state": "ready",
                "cleaned_at": None,
                "object_key": "chat-uploads/u/up-1/n.md",
            },
        ),
    )

    def _fake_chunks(object_key: str, *, chunk_size: int = 65536):
        yield b"from-dalton-upload"

    chunks_mock = create_autospec(
        fe_attachments.iter_stored_object_chunks, side_effect=_fake_chunks
    )
    monkeypatch.setattr(fe_attachments, "iter_stored_object_chunks", chunks_mock)
    msg = await fe_attachments.build_user_message_with_attachments(
        "q",
        [
            {
                "index": 0,
                "name": "n.md",
                "mime_type": "text/markdown",
                "size": 18,
                "kind": "text",
                "upload_id": "up-1",
                "sender_id": "u-sender",
            }
        ],
        user_id="u-other",
    )
    assert "from-dalton-upload" in msg["content"]

    # Invalid UTF-8 text rejected strictly (no errors='replace')
    chunks_mock.side_effect = None
    chunks_mock.return_value = iter([b"\xff\xfe\x80"])
    with pytest.raises(HTTPException) as utf_exc:
        await fe_attachments.build_user_message_with_attachments(
            "q",
            [
                {
                    "index": 0,
                    "name": "bad.txt",
                    "mime_type": "text/plain",
                    "size": 3,
                    "kind": "text",
                    "upload_id": "up-1",
                    "sender_id": "u-sender",
                }
            ],
            user_id="u-sender",
        )
    assert utf_exc.value.status_code == 400


@pytest.mark.asyncio
async def test_claude_code_skips_credit_gate_and_outer_cancel_matches_usage_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Outer cancellation records usage with status='cancelled' matching finalized row
    lock_conn = _FakeLockConn()
    persisted_statuses: list[str] = []
    finalized_statuses: list[str] = []

    monkeypatch.setattr(
        fe_runner,
        "build_fresh_eyes_tools",
        create_autospec(fe_runner.build_fresh_eyes_tools, return_value=[]),
    )
    monkeypatch.setattr(
        fe_store,
        "is_cancel_requested",
        create_autospec(fe_store.is_cancel_requested, return_value=False),
    )
    monkeypatch.setattr(
        fe_runner,
        "get_shared_pubsub_client",
        create_autospec(fe_runner.get_shared_pubsub_client, return_value=None),
    )
    monkeypatch.setattr(
        fe_runner,
        "apply_fetch_override",
        create_autospec(fe_runner.apply_fetch_override, return_value=None),
    )
    gate_spy = create_autospec(fe_runner.maybe_build_local_run_gate, return_value=None)
    monkeypatch.setattr(fe_runner, "maybe_build_local_run_gate", gate_spy)

    async def _slow_stream(self, graph, input_state, config):
        await asyncio.sleep(10)
        yield 'id: 1\nevent: message_chunk\ndata: {"content": "never", "content_type": "text"}\n\n'

    monkeypatch.setattr(fe_runner.RunSSEProducer, "stream_workflow", _slow_stream)
    monkeypatch.setattr(
        fe_runner,
        "resolve_user_locale",
        create_autospec(fe_runner.resolve_user_locale, return_value="zh-CN"),
    )
    monkeypatch.setattr(
        fe_runner,
        "resolve_user_timezone_name",
        create_autospec(fe_runner.resolve_user_timezone_name, return_value=("UTC", "default")),
    )
    monkeypatch.setattr(
        fe_runner,
        "build_fresh_eyes_graph",
        create_autospec(
            fe_runner.build_fresh_eyes_graph,
            return_value=SimpleNamespace(_turn=lambda **_kw: None),
        ),
    )

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _fake_tracked(thread_id, write):
        try:
            yield SimpleNamespace(get_per_call_records=lambda: [{"model": "m"}])
        finally:
            await write([{"model": "m"}], "cancelled")

    monkeypatch.setattr(fe_runner, "tracked_calls", _fake_tracked)

    async def _rec_usage(
        *, attempt_id, parent_thread_id, workspace_id, user_id, records, status
    ):
        persisted_statuses.append(status)
        return {"status": status}

    async def _rec_finalize(
        fresh_eyes_id,
        attempt_id,
        *,
        status,
        reply_text,
        process_items,
        sources,
        error=None,
        usage=None,
        conn=None,
    ):
        finalized_statuses.append(status)
        return {"fresh_eyes_id": fresh_eyes_id, "current_attempt_id": attempt_id, "status": status, "error": error}

    monkeypatch.setattr(
        fe_runner,
        "_persist_attempt_usage",
        create_autospec(fe_runner._persist_attempt_usage, side_effect=_rec_usage),
    )
    monkeypatch.setattr(
        fe_store,
        "finalize_attempt",
        create_autospec(fe_store.finalize_attempt, side_effect=_rec_finalize),
    )
    monkeypatch.setattr(
        fe_stream,
        "append_run_end_event",
        create_autospec(fe_stream.append_run_end_event, return_value=None),
    )

    task = asyncio.create_task(
        fe_runner.run_fresh_eyes_attempt(
            lock_conn=lock_conn,
            fresh_eyes_id=str(uuid4()),
            attempt_id=str(uuid4()),
            parent_thread_id=str(uuid4()),
            workspace_id=str(uuid4()),
            user_id="u-1",
            question="hi",
            model_name="claude-code-sonnet",
            reasoning_effort=None,
            config=SimpleNamespace(llm=SimpleNamespace(name="claude-code-sonnet"), llm_client=object()),
            claude_code_launcher=object(),
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    await task

    gate_spy.assert_not_called()
    assert persisted_statuses == ["cancelled"]
    assert finalized_statuses == ["cancelled"]
    assert lock_conn.closed is True


@pytest.mark.asyncio
async def test_retry_crashed_in_progress_row_preserves_internal_attachment_refs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fid = str(uuid4())
    tid = str(uuid4())
    rid = str(uuid4())
    old_aid = str(uuid4())
    internal_ref = {
        "index": 0,
        "name": "report.pdf",
        "mime_type": "application/pdf",
        "size": 128,
        "kind": "pdf",
        "attachment_id": "att-1",
        "sender_id": "u-sender",
    }
    crashed_row = {
        "fresh_eyes_id": fid,
        "parent_thread_id": tid,
        "parent_response_id": rid,
        "parent_turn_index": 0,
        "user_id": "u-owner",
        "question": "q",
        "question_modified": False,
        "attachment_refs": [internal_ref],
        "model_name": "m1",
        "reasoning_effort": None,
        "current_attempt_id": old_aid,
        "status": "in_progress",
    }
    public_recovered = {
        **crashed_row,
        "status": "interrupted",
        "attachment_refs": [
            {k: internal_ref[k] for k in ("index", "name", "mime_type", "size", "kind")}
        ],
    }
    spawned: list[dict[str, Any]] = []

    monkeypatch.setattr(fe_router, "_authorize_write", create_autospec(fe_router._authorize_write, return_value={}))
    monkeypatch.setattr(
        fe_router,
        "check_thread_not_purging_fast",
        create_autospec(fe_router.check_thread_not_purging_fast, return_value=None),
    )
    monkeypatch.setattr(fe_store, "get_run", create_autospec(fe_store.get_run, return_value=crashed_row))
    monkeypatch.setattr(
        fe_runner, "recover_if_orphaned", create_autospec(fe_runner.recover_if_orphaned, return_value=public_recovered)
    )
    monkeypatch.setattr(
        fe_runner,
        "resolve_fresh_eyes_config",
        create_autospec(
            fe_runner.resolve_fresh_eyes_config,
            return_value=SimpleNamespace(llm=SimpleNamespace(name="m1"), llm_client=object()),
        ),
    )
    monkeypatch.setattr(
        fe_runner,
        "resolve_fresh_eyes_claude_code_launcher",
        create_autospec(fe_runner.resolve_fresh_eyes_claude_code_launcher, return_value=None),
    )
    monkeypatch.setattr(
        fe_runner, "admit_fresh_eyes", create_autospec(fe_runner.admit_fresh_eyes, return_value=None)
    )
    monkeypatch.setattr(
        fe_store,
        "get_parent_turn",
        create_autospec(fe_store.get_parent_turn, return_value={"workspace_id": "w1"}),
    )
    monkeypatch.setattr(
        fe_router,
        "_acquire_session_lock_conn",
        create_autospec(fe_router._acquire_session_lock_conn, return_value=_FakeLockConn()),
    )

    async def _fake_start_retry(fresh_eyes_id, new_attempt_id, *, parent_thread_id, user_id, conn=None):
        assert parent_thread_id == tid
        assert user_id == "u-retry"
        return {**public_recovered, "status": "in_progress", "current_attempt_id": new_attempt_id}

    monkeypatch.setattr(
        fe_store,
        "start_retry_attempt",
        create_autospec(fe_store.start_retry_attempt, side_effect=_fake_start_retry),
    )
    monkeypatch.setattr(fe_router, "_spawn_attempt_task", lambda **kw: spawned.append(kw))

    await fe_router.retry_fresh_eyes_endpoint(fid, user_id="u-retry")
    assert len(spawned) == 1
    assert spawned[0]["attachment_refs"] == [internal_ref]


@pytest.mark.asyncio
async def test_storage_none_or_upload_over_cap_return_400_and_db_attachment_id_roundtrip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # get_bytes returning None -> 400 (no TypeError)
    monkeypatch.setattr(fe_attachments, "get_bytes", create_autospec(fe_attachments.get_bytes, return_value=None))
    with pytest.raises(HTTPException) as exc_none:
        await fe_attachments.build_user_message_with_attachments(
            "q",
            [{"index": 0, "name": "gone.txt", "mime_type": "text/plain", "size": 5, "kind": "text", "object_key": "k"}],
            user_id="u1",
        )
    assert exc_none.value.status_code == 400
    assert "这份附件无法带入：gone.txt" in str(exc_none.value.detail)

    # _read_chat_upload_bounded over-cap -> 400 (not ValueError)
    monkeypatch.setattr(
        fe_attachments.chat_uploads_db,
        "get_upload",
        create_autospec(
            fe_attachments.chat_uploads_db.get_upload,
            return_value={
                "upload_id": "up-big",
                "user_id": "u1",
                "state": "ready",
                "cleaned_at": None,
                "object_key": "chat-uploads/u1/big.txt",
            },
        ),
    )

    def _huge_chunks(object_key: str, *, chunk_size: int = 65536):
        yield b"x" * (fe_attachments.TEXT_MAX_BYTES + 1)

    monkeypatch.setattr(
        fe_attachments,
        "iter_stored_object_chunks",
        create_autospec(fe_attachments.iter_stored_object_chunks, side_effect=_huge_chunks),
    )
    with pytest.raises(HTTPException) as exc_cap:
        await fe_attachments.build_user_message_with_attachments(
            "q",
            [{"index": 0, "name": "big.txt", "mime_type": "text/plain", "size": 10, "kind": "text", "upload_id": "up-big"}],
            user_id="u1",
        )
    assert exc_cap.value.status_code == 400
    assert "这份附件无法带入：big.txt" in str(exc_cap.value.detail)

    # No-object-storage deployment: build_attachment_metadata records attachment_id
    # and fresh-eyes loads bytes from chat_attachments.content.
    from src.server.models.chat_attachment import StoredSource, TurnAttachment, TurnAttachments
    from src.server.utils.multimodal_context import build_attachment_metadata

    att = TurnAttachment(
        name="notes.txt",
        mime_type="text/plain",
        size=11,
        source=StoredSource(
            load=create_autospec(fe_attachments.chat_att_db.get_content, return_value=b"db-contents"),
            attachment_id="att-db-1",
            object_key=None,
        ),
    )
    [meta] = await build_attachment_metadata(TurnAttachments([att]), "t-1")
    assert meta["attachment_id"] == "att-db-1"
    assert fe_attachments.classify_attachment(meta, 0)["kind"] == "text"

    monkeypatch.setattr(
        fe_attachments.chat_att_db,
        "find_for_turn",
        create_autospec(
            fe_attachments.chat_att_db.find_for_turn,
            return_value=[{"attachment_id": "att-db-1", "has_content": True, "object_key": None}],
        ),
    )
    monkeypatch.setattr(
        fe_attachments.chat_att_db,
        "get_content",
        create_autospec(fe_attachments.chat_att_db.get_content, return_value=b"db-contents"),
    )
    msg = await fe_attachments.build_user_message_with_attachments(
        "q",
        [{**meta, "index": 0, "kind": "text", "mime_type": "text/plain", "sender_id": "u-sender"}],
        user_id="u-other",
    )
    assert "db-contents" in msg["content"]


@pytest.mark.asyncio
async def test_claude_code_close_finishes_before_usage_and_lock_and_status_matches(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    events: list[str] = []
    stream_started = asyncio.Event()
    close_started = asyncio.Event()
    allow_close_finish = asyncio.Event()
    persisted_statuses: list[str] = []
    finalized_statuses: list[str] = []
    work_dir = tmp_path / "cc-attempt"
    work_dir.mkdir()

    closing: list[asyncio.Future[None]] = []

    async def _do_close() -> None:
        events.append("close_start")
        close_started.set()
        await allow_close_finish.wait()
        events.append("close_done")

    async def _close(*_args: Any) -> None:
        if not closing:
            closing.append(asyncio.ensure_future(_do_close()))
        await asyncio.shield(closing[0])

    fake_turn = create_autospec(ClaudeTurn, instance=True)
    fake_turn._run = SimpleNamespace(prepared=SimpleNamespace(cwd=str(work_dir)))
    fake_turn.close.side_effect = _close

    async def _fake_stream(self, graph, input_state, run_config):
        graph._turn()
        events.append("stream_started")
        stream_started.set()
        try:
            await asyncio.sleep(10)
            if False:
                yield ""
        finally:
            # Simulate asyncio.shield detaching close on cancel
            asyncio.create_task(fake_turn.close())

    monkeypatch.setattr(fe_runner.RunSSEProducer, "stream_workflow", _fake_stream)
    monkeypatch.setattr(
        fe_runner,
        "build_fresh_eyes_tools",
        create_autospec(fe_runner.build_fresh_eyes_tools, return_value=[]),
    )
    monkeypatch.setattr(
        fe_runner,
        "build_fresh_eyes_graph",
        create_autospec(fe_runner.build_fresh_eyes_graph, return_value=SimpleNamespace(_turn=lambda **_kw: fake_turn)),
    )
    monkeypatch.setattr(
        fe_runner,
        "get_shared_pubsub_client",
        create_autospec(fe_runner.get_shared_pubsub_client, return_value=None),
    )
    monkeypatch.setattr(
        fe_runner, "resolve_user_locale", create_autospec(fe_runner.resolve_user_locale, return_value="zh-CN")
    )
    monkeypatch.setattr(
        fe_runner,
        "apply_fetch_override",
        create_autospec(fe_runner.apply_fetch_override, return_value=None),
    )
    monkeypatch.setattr(
        fe_runner,
        "resolve_user_timezone_name",
        create_autospec(fe_runner.resolve_user_timezone_name, return_value=("UTC", "default")),
    )
    # Simulate durable stop already written before restart drain outer cancel fires.
    monkeypatch.setattr(
        fe_store,
        "is_cancel_requested",
        create_autospec(fe_store.is_cancel_requested, return_value=True),
    )

    @contextlib.asynccontextmanager
    async def _fake_tracked_calls(thread_id, write):
        class _T:
            def get_per_call_records(self):
                return [{"model": "claude-code-sonnet", "input_tokens": 1, "output_tokens": 1}]

        t = _T()
        try:
            yield t
        finally:
            await write(t.get_per_call_records(), "error")

    monkeypatch.setattr(fe_runner, "tracked_calls", _fake_tracked_calls)

    async def _rec_usage(**kw):
        events.append("usage_persisted")
        persisted_statuses.append(kw["status"])
        return {"total_credits": 0.0}

    async def _rec_finalize(
        fresh_eyes_id,
        attempt_id,
        *,
        status,
        reply_text,
        process_items,
        sources,
        error=None,
        usage=None,
        conn=None,
    ):
        events.append("finalized")
        finalized_statuses.append(status)
        return {"fresh_eyes_id": fresh_eyes_id, "current_attempt_id": attempt_id, "status": status, "error": error}

    monkeypatch.setattr(
        fe_runner,
        "_persist_attempt_usage",
        create_autospec(fe_runner._persist_attempt_usage, side_effect=_rec_usage),
    )
    monkeypatch.setattr(
        fe_store,
        "finalize_attempt",
        create_autospec(fe_store.finalize_attempt, side_effect=_rec_finalize),
    )
    monkeypatch.setattr(
        fe_stream,
        "append_run_end_event",
        create_autospec(fe_stream.append_run_end_event, return_value=None),
    )

    class _RecordingLockConn(_FakeLockConn):
        async def close(self):
            events.append("lock_closed")
            await super().close()

    lock_conn = _RecordingLockConn()
    drain_flag = [True]
    task = asyncio.create_task(
        fe_runner.run_fresh_eyes_attempt(
            lock_conn=lock_conn,
            fresh_eyes_id=str(uuid4()),
            attempt_id=str(uuid4()),
            parent_thread_id=str(uuid4()),
            workspace_id=str(uuid4()),
            user_id="u-1",
            question="hi",
            model_name="claude-code-sonnet",
            reasoning_effort=None,
            config=SimpleNamespace(llm=SimpleNamespace(name="claude-code-sonnet"), llm_client=object()),
            claude_code_launcher=object(),
            drain_flag=drain_flag,
        )
    )
    await asyncio.wait_for(stream_started.wait(), timeout=2.0)
    task.cancel()
    await asyncio.wait_for(close_started.wait(), timeout=2.0)
    await asyncio.sleep(0.05)
    # While close is still pending, neither usage nor finalize nor lock_close ran.
    assert "usage_persisted" not in events
    assert "finalized" not in events
    assert "lock_closed" not in events
    allow_close_finish.set()
    await task

    assert events.index("close_done") < events.index("usage_persisted") < events.index("finalized") < events.index("lock_closed")
    assert not work_dir.exists()
    assert persisted_statuses == ["cancelled"]
    assert finalized_statuses == ["cancelled"]


@pytest.mark.asyncio
async def test_graph_attaches_multimodal_strip_and_purge_waits_for_terminal_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.services import integration_data_purge as purge_mod
    from src.server.services import writer_guard

    # MultimodalStripMiddleware is wired on the ordinary model graph.
    from harness.agent.middleware.file_operations.multimodal_strip import MultimodalStripMiddleware

    captured_mw: list[Any] = []
    orig_create_agent = fe_runner.create_agent

    def _spy_create_agent(*args, **kwargs):
        captured_mw.extend(kwargs.get("middleware") or [])
        return orig_create_agent(*args, **kwargs)

    monkeypatch.setattr(fe_runner, "create_agent", _spy_create_agent)
    model = _CapturingChatModel(messages=iter([AIMessage(content="ok")]))
    fe_runner.build_fresh_eyes_graph(
        llm_client=model,
        system_prompt="sys",
        tools=[],
        agent_config=SimpleNamespace(llm=SimpleNamespace(name="m"), input_modalities=None),
    )
    assert any(isinstance(m, MultimodalStripMiddleware) for m in captured_mw)

    # Purge waits for advisory lock release even when the row in range is already terminal,
    # and does NOT call request_cancel / publish_cancel on that terminal row.
    tid = str(uuid4())
    fid_term = str(uuid4())
    aid_term = str(uuid4())
    lock_probes = [True, False]

    class _Cur:
        def __init__(self, rows):
            self._rows = list(rows)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

        async def execute(self, *_a):
            return None

        async def fetchall(self):
            return self._rows.pop(0) if self._rows else []

        async def fetchone(self):
            return (True,)

    class _Conn:
        def __init__(self, rows=()):
            self._cur = _Cur(rows)

        def cursor(self, **_kw):
            return self._cur

        async def execute(self, *_a):
            return self._cur

        async def close(self):
            return None

    @contextlib.asynccontextmanager
    async def _get_conn():
        yield _Conn([[], [], [(fid_term, aid_term, "completed")]])

    req_cancel = create_autospec(fe_store.request_cancel, return_value=None)
    pub_cancel = create_autospec(fe_stream.publish_cancel, return_value=None)

    monkeypatch.setattr(purge_mod, "get_db_connection", _get_conn)
    monkeypatch.setattr(
        purge_mod.db_pool,
        "open_session_connection",
        create_autospec(purge_mod.db_pool.open_session_connection, return_value=_Conn()),
    )
    monkeypatch.setattr(
        writer_guard,
        "held_task_namespaces",
        create_autospec(writer_guard.held_task_namespaces, return_value=set()),
    )
    monkeypatch.setattr(fe_store, "request_cancel", req_cancel)
    monkeypatch.setattr(fe_stream, "publish_cancel", pub_cancel)
    monkeypatch.setattr(
        fe_store,
        "is_advisory_lock_held",
        create_autospec(fe_store.is_advisory_lock_held, side_effect=lock_probes),
    )

    await purge_mod._cancel_and_drain_thread(tid, min_turn=1, max_turn=2, timeout_s=1.0)
    req_cancel.assert_not_awaited()
    pub_cancel.assert_not_awaited()
    assert lock_probes == [True, False]
    assert fe_store.is_advisory_lock_held.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("image_format", "accepted"), [("PNG", True), ("BMP", False)])
async def test_claude_code_takes_only_the_common_image_formats(
    monkeypatch: pytest.MonkeyPatch, image_format: str, accepted: bool
) -> None:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buf, image_format)
    monkeypatch.setattr(
        fe_attachments,
        "_read_ref_bytes",
        create_autospec(fe_attachments._read_ref_bytes, return_value=buf.getvalue()),
    )
    monkeypatch.setattr(
        fe_attachments,
        "is_claude_code_model",
        create_autospec(fe_attachments.is_claude_code_model, return_value=True),
    )
    built = fe_attachments.build_user_message_with_attachments(
        "看图",
        [{"index": 0, "kind": "image", "name": "pic", "mime_type": f"image/{image_format.lower()}"}],
        user_id="u-1",
        effective_model="claude-code-sonnet",
    )
    if accepted:
        assert await built
    else:
        with pytest.raises(HTTPException) as exc:
            await built
        assert exc.value.status_code == 400
