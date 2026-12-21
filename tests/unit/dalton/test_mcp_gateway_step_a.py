"""Unit tests for MCP gateway Step A: follow-up, cancel, per-run reads, and turn origin."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from mcp.server.mcpserver import MCPServer
from starlette.datastructures import Headers

from src.dalton.mcp_gateway import (
    agent_tools,
    agent_tools_more,
    guards,
    ownership,
    server as mcp_server_mod,
    shared,
)
from src.dalton.turn_origin import (
    apply_turn_origin_tags,
    is_user_started_turn,
    stamp_turn_sender_token,
)
from src.server.app.threads import messaging as threads_messaging
from src.server.dependencies.principal import Principal
from src.server.models.chat import ChatRequest
from src.server.services.history.committed import CommittedTexts


class _FakeRedisClient:
    def __init__(self) -> None:
        self.store: dict[str, Any] = {}
        self.ttls: dict[str, int] = {}

    async def incr(self, key: str) -> int:
        val = int(self.store.get(key, 0)) + 1
        self.store[key] = val
        return val

    async def expire(self, key: str, ttl: int) -> bool:
        self.ttls[key] = ttl
        return True

    async def get(self, key: str) -> Any:
        return self.store.get(key)

    async def set(
        self,
        key: str,
        value: Any,
        *,
        nx: bool = False,
        ex: int | None = None,
    ) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def setex(self, key: str, ttl: int, value: Any) -> bool:
        self.store[key] = value
        self.ttls[key] = ttl
        return True

    async def eval(self, _script: str, _numkeys: int, key: str, token: str) -> int:
        if self.store.get(key) == token:
            self.store.pop(key, None)
            return 1
        return 0


class _FakeCacheWrapper:
    def __init__(self, client: _FakeRedisClient) -> None:
        self.client = client
        self.enabled = True

    async def release_lock(self, key: str, token: str) -> None:
        if self.client.store.get(key) == token:
            self.client.store.pop(key, None)


def _decode(res: Any) -> dict[str, Any]:
    if getattr(res, "structured_content", None) is not None:
        return dict(res.structured_content)
    return json.loads(res.content[0].text)


def _bind(
    *,
    user_id: str = "ext-user-1",
    auth: str = "oauth",
    scopes: tuple[str, ...] = ("agent:read", "agent:run", "data:read", "workspace:write"),
) -> tuple[Any, Any]:
    principal = Principal(
        user_id=user_id,
        auth=auth,  # type: ignore[arg-type]
        client_id="https://client.example/mcp.json" if auth == "oauth" else None,
        scopes=scopes,
    )
    return (
        mcp_server_mod._current_principal.set(principal),
        mcp_server_mod._current_grant_id.set(str(uuid4()) if auth == "oauth" else None),
    )


def _unbind(tokens: tuple[Any, Any]) -> None:
    mcp_server_mod._current_principal.reset(tokens[0])
    mcp_server_mod._current_grant_id.reset(tokens[1])


def _own_thread_meta(
    *,
    user_id: str = "ext-user-1",
    workspace_id: str,
    **overrides: Any,
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "user_id": user_id,
        "owner_id": user_id,
        "thread_user_id": user_id,
        "workspace_owner_id": user_id,
        "workspace_status": "active",
        "workspace_id": workspace_id,
        "group_chat": False,
        "bot_id": None,
        "bot_role": None,
        "is_side_chat": False,
        "metadata": {},
    }
    base.update(overrides)
    return base


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    fake_redis = _FakeRedisClient()
    cache = _FakeCacheWrapper(fake_redis)
    monkeypatch.setenv("DALTON_PUBLIC_URL", "https://dalton.example.com")
    monkeypatch.setattr(guards, "get_cache_client", lambda: cache)
    monkeypatch.setattr(shared, "get_cache_client", lambda: cache)

    tier_mock = create_autospec(guards.get_user_tier, spec_set=True, return_value="external")
    monkeypatch.setattr(guards, "get_user_tier", tier_mock)
    monkeypatch.setattr(agent_tools, "get_user_tier", tier_mock)

    open_runs_mock = create_autospec(
        guards.tl_db.open_runs_of_user, spec_set=True, return_value=[]
    )
    monkeypatch.setattr(guards.tl_db, "open_runs_of_user", open_runs_mock)
    open_execs_mock = create_autospec(
        guards._open_automation_executions_of_user, spec_set=True, return_value=[]
    )
    monkeypatch.setattr(guards, "_open_automation_executions_of_user", open_execs_mock)

    audit_mock = create_autospec(guards._write_audit_log_row, spec_set=True, return_value=None)
    monkeypatch.setattr(guards, "_write_audit_log_row", audit_mock)
    monkeypatch.setattr(
        shared,
        "_db_get_grant",
        create_autospec(shared._db_get_grant, spec_set=True, return_value=None),
    )

    server = MCPServer("dalton-test-step-a")
    agent_tools.register_agent_tools(server)
    agent_tools_more.register_more_agent_tools(server)
    return {"server": server, "redis": fake_redis, "audit": audit_mock}


class TestTurnSenderTokenProvenance:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("auth_kind", ["oauth", "pat"])
    async def test_dispatch_writes_turn_sender_token_and_is_not_user_started(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        auth_kind: str,
    ) -> None:
        ws_id = str(uuid4())
        captured_bodies: list[dict[str, Any]] = []
        captured_headers: list[Headers] = []
        mini_app = FastAPI()

        @mini_app.post("/api/v1/threads/{thread_id}/messages")
        async def _recv(thread_id: str, request: Request) -> dict[str, Any]:
            body = await request.json()
            captured_bodies.append(body)
            captured_headers.append(request.headers)
            return {"status": "dispatched", "thread_id": thread_id, "run_id": str(uuid4())}

        monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "s" * 40)
        monkeypatch.setattr(shared, "get_asgi_app", lambda: mini_app)
        monkeypatch.setattr(
            agent_tools.ws_db,
            "get_or_create_home_workspace",
            create_autospec(
                agent_tools.ws_db.get_or_create_home_workspace,
                spec_set=True,
                return_value={"workspace_id": ws_id, "user_id": "ext-user-1"},
            ),
        )
        monkeypatch.setattr(
            agent_tools.conv_db,
            "create_thread",
            create_autospec(
                agent_tools.conv_db.create_thread,
                spec_set=True,
                side_effect=lambda **kw: {"conversation_thread_id": kw["conversation_thread_id"]},
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(agent_tools.tl_db.find_run_by_request_key, spec_set=True, return_value=None),
        )

        tokens = _bind(auth=auth_kind)
        try:
            res = await env["server"].call_tool(
                "submit_research_task",
                {"prompt": "测试回合来源标记"},
            )
        finally:
            _unbind(tokens)

        assert res.is_error is False
        assert len(captured_bodies) == 1
        assert captured_bodies[0]["turn_sender_token"] == auth_kind

        # Verify server-token request path preserves turn_sender_token and marks turn non-user-started.
        chat_req = ChatRequest.model_validate(captured_bodies[0])
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/threads/x/messages",
            "headers": [(b"x-service-token", ("s" * 40).encode())],
        }
        raw_req = Request(scope)
        monkeypatch.setattr(threads_messaging, "is_server_request", lambda _r: True)
        preserved = threads_messaging._client_body(chat_req, raw_req, user_id="ext-user-1")
        assert preserved.turn_sender_token == auth_kind

        service_principal = Principal(user_id="ext-user-1", auth="service")
        stamped = stamp_turn_sender_token(service_principal, preserved)
        assert stamped.turn_sender_token == auth_kind

        run_meta: dict[str, Any] = {}
        extra_cfg = apply_turn_origin_tags(run_meta, None, service_principal, stamped, raw_req)
        assert run_meta["turn_sender_token"] == auth_kind
        assert extra_cfg is not None and extra_cfg["turn_sender_token"] == auth_kind
        assert is_user_started_turn({"configurable": extra_cfg, "metadata": {"origin": "user"}}) is False

    @pytest.mark.asyncio
    async def test_run_company_model_passes_turn_sender_token(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ws_id = str(uuid4())
        rid = str(uuid4())
        dispatch_mock = create_autospec(
            agent_tools_more._dispatch_thread_message_asgi,
            spec_set=True,
            return_value=(200, {"status": "dispatched", "run_id": rid}),
        )
        monkeypatch.setattr(
            agent_tools_more,
            "require_workspace_access",
            create_autospec(
                agent_tools_more.require_workspace_access,
                spec_set=True,
                return_value={"workspace_id": ws_id, "user_id": "ext-user-1", "is_home": False},
            ),
        )
        monkeypatch.setattr(
            agent_tools_more.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools_more.tl_db.find_run_by_request_key, spec_set=True, return_value=None
            ),
        )
        monkeypatch.setattr(
            agent_tools_more.tl_db,
            "get_run",
            create_autospec(agent_tools_more.tl_db.get_run, spec_set=True, return_value=None),
        )
        monkeypatch.setattr(
            agent_tools_more.conv_db,
            "create_thread",
            create_autospec(
                agent_tools_more.conv_db.create_thread,
                spec_set=True,
                side_effect=lambda **kw: {"conversation_thread_id": kw["conversation_thread_id"]},
            ),
        )
        monkeypatch.setattr(agent_tools_more, "_dispatch_thread_message_asgi", dispatch_mock)

        tokens = _bind(auth="pat")
        try:
            res = await env["server"].call_tool(
                "run_company_model",
                {"workspace_id": ws_id, "ticker": "NVDA", "mode": "update"},
            )
        finally:
            _unbind(tokens)

        assert res.is_error is False
        assert dispatch_mock.await_args.kwargs["turn_sender_token"] == "pat"


class TestFollowUpSubmission:
    @pytest.mark.asyncio
    async def test_follow_up_own_thread_succeeds_without_creating_thread(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ws_id = str(uuid4())
        tid = str(uuid4())
        rid = str(uuid4())
        create_mock = create_autospec(agent_tools.conv_db.create_thread, spec_set=True)
        dispatch_mock = create_autospec(
            agent_tools._dispatch_thread_message_asgi,
            spec_set=True,
            return_value=(200, {"status": "dispatched", "thread_id": tid, "run_id": rid}),
        )
        monkeypatch.setattr(
            ownership.conv_db,
            "get_thread_auth_meta",
            create_autospec(
                ownership.conv_db.get_thread_auth_meta,
                spec_set=True,
                return_value=_own_thread_meta(workspace_id=ws_id),
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "get_latest_attempt",
            create_autospec(
                agent_tools.tl_db.get_latest_attempt,
                spec_set=True,
                return_value={"conversation_response_id": str(uuid4()), "status": "completed"},
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(agent_tools.tl_db.find_run_by_request_key, spec_set=True, return_value=None),
        )
        monkeypatch.setattr(agent_tools.conv_db, "create_thread", create_mock)
        monkeypatch.setattr(agent_tools, "_dispatch_thread_message_asgi", dispatch_mock)

        tokens = _bind(auth="oauth")
        try:
            res = await env["server"].call_tool(
                "submit_research_task",
                {"prompt": "继续分析毛利率", "thread_id": tid, "workspace_id": ws_id},
            )
        finally:
            _unbind(tokens)

        assert res.is_error is False
        body = _decode(res)
        assert body["task_id"] == tid
        assert body["run_id"] == rid
        assert body["workspace_id"] == ws_id
        create_mock.assert_not_awaited()
        assert dispatch_mock.await_args.kwargs["thread_id"] == tid
        assert dispatch_mock.await_args.kwargs["turn_sender_token"] == "oauth"

    @pytest.mark.asyncio
    async def test_follow_up_rejects_workspace_mismatch(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ws_id = str(uuid4())
        other_ws_id = str(uuid4())
        tid = str(uuid4())
        monkeypatch.setattr(
            ownership.conv_db,
            "get_thread_auth_meta",
            create_autospec(
                ownership.conv_db.get_thread_auth_meta,
                spec_set=True,
                return_value=_own_thread_meta(workspace_id=ws_id),
            ),
        )
        tokens = _bind()
        try:
            res = await env["server"].call_tool(
                "submit_research_task",
                {"prompt": "追问", "thread_id": tid, "workspace_id": other_ws_id},
            )
        finally:
            _unbind(tokens)

        assert res.is_error is True
        assert _decode(res)["error"] == "invalid_argument"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "label,overrides",
        [
            ("foreign_owner", {"user_id": "other-user"}),
            ("colleague_workspace", {"workspace_owner_id": "colleague-1"}),
            ("deleted_workspace", {"workspace_status": "deleted"}),
            ("unbound_workspace", {"workspace_status": "unbound"}),
            ("group_chat", {"group_chat": True}),
            ("bot_conversation", {"bot_id": str(uuid4()), "bot_role": "conversation"}),
            ("side_chat_flag", {"is_side_chat": True}),
            ("side_chat_meta", {"metadata": {"fork": {"kind": "side_chat"}}}),
        ],
    )
    async def test_follow_up_whitelist_returns_not_found(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        label: str,
        overrides: dict[str, Any],
    ) -> None:
        ws_id = str(uuid4())
        tid = str(uuid4())
        meta = _own_thread_meta(workspace_id=ws_id, **overrides)
        monkeypatch.setattr(
            ownership.conv_db,
            "get_thread_auth_meta",
            create_autospec(ownership.conv_db.get_thread_auth_meta, spec_set=True, return_value=meta),
        )
        tokens = _bind()
        try:
            res = await env["server"].call_tool(
                "submit_research_task",
                {"prompt": f"追问-{label}", "thread_id": tid},
            )
        finally:
            _unbind(tokens)

        assert res.is_error is True
        assert _decode(res)["error"] == "not_found"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "latest_status",
        ["in_progress", "interrupted"],
    )
    async def test_follow_up_busy_skips_quota_admission(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        latest_status: str,
    ) -> None:
        ws_id = str(uuid4())
        tid = str(uuid4())
        entered_admission = False

        @asynccontextmanager
        async def _spy_admission(**_kwargs: Any):
            nonlocal entered_admission
            entered_admission = True
            yield

        monkeypatch.setattr(
            ownership.conv_db,
            "get_thread_auth_meta",
            create_autospec(
                ownership.conv_db.get_thread_auth_meta,
                spec_set=True,
                return_value=_own_thread_meta(workspace_id=ws_id),
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "get_latest_attempt",
            create_autospec(
                agent_tools.tl_db.get_latest_attempt,
                spec_set=True,
                return_value={"conversation_response_id": str(uuid4()), "status": latest_status},
            ),
        )
        monkeypatch.setattr(agent_tools, "task_dispatch_admission", _spy_admission)

        tokens = _bind()
        try:
            res = await env["server"].call_tool(
                "submit_research_task",
                {"prompt": "追问", "thread_id": tid},
            )
        finally:
            _unbind(tokens)

        assert res.is_error is True
        assert _decode(res)["error"] == "busy"
        assert entered_admission is False
        assert not any(k.startswith("dalton:mcp:quota:task:") for k in env["redis"].store)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "detail_code,expected_error",
        [
            ("running", "busy"),
            ("stopping", "busy"),
            ("compacting", "busy"),
            ("stale_retry", "conflict"),
        ],
    )
    async def test_follow_up_409_maps_only_busy_codes_to_busy(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        detail_code: str,
        expected_error: str,
    ) -> None:
        ws_id = str(uuid4())
        tid = str(uuid4())
        monkeypatch.setattr(
            ownership.conv_db,
            "get_thread_auth_meta",
            create_autospec(
                ownership.conv_db.get_thread_auth_meta,
                spec_set=True,
                return_value=_own_thread_meta(workspace_id=ws_id),
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "get_latest_attempt",
            create_autospec(agent_tools.tl_db.get_latest_attempt, spec_set=True, return_value=None),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(agent_tools.tl_db.find_run_by_request_key, spec_set=True, return_value=None),
        )
        monkeypatch.setattr(
            agent_tools,
            "_dispatch_thread_message_asgi",
            create_autospec(
                agent_tools._dispatch_thread_message_asgi,
                spec_set=True,
                return_value=(409, {"detail": {"code": detail_code, "message": "conflict"}}),
            ),
        )

        tokens = _bind()
        try:
            res = await env["server"].call_tool(
                "submit_research_task",
                {"prompt": "追问", "thread_id": tid},
            )
        finally:
            _unbind(tokens)

        assert res.is_error is True
        assert _decode(res)["error"] == expected_error

    @pytest.mark.asyncio
    async def test_follow_up_dispatch_failure_does_not_delete_existing_thread(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ws_id = str(uuid4())
        tid = str(uuid4())
        delete_mock = create_autospec(
            guards.conv_db.delete_unused_thread, spec_set=True, return_value=True
        )
        monkeypatch.setattr(guards.conv_db, "delete_unused_thread", delete_mock)
        monkeypatch.setattr(
            ownership.conv_db,
            "get_thread_auth_meta",
            create_autospec(
                ownership.conv_db.get_thread_auth_meta,
                spec_set=True,
                return_value=_own_thread_meta(workspace_id=ws_id),
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "get_latest_attempt",
            create_autospec(agent_tools.tl_db.get_latest_attempt, spec_set=True, return_value=None),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(agent_tools.tl_db.find_run_by_request_key, spec_set=True, return_value=None),
        )
        monkeypatch.setattr(
            agent_tools,
            "_dispatch_thread_message_asgi",
            create_autospec(
                agent_tools._dispatch_thread_message_asgi,
                spec_set=True,
                return_value=(500, {"detail": "boom"}),
            ),
        )

        tokens = _bind()
        try:
            res = await env["server"].call_tool(
                "submit_research_task",
                {"prompt": "追问失败", "thread_id": tid},
            )
        finally:
            _unbind(tokens)

        assert res.is_error is True
        assert _decode(res)["error"] == "dispatch_failed"
        delete_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_implicit_idempotency_includes_thread_id_and_explicit_checks_target(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ws_id = str(uuid4())
        tid_a = str(uuid4())
        tid_b = str(uuid4())
        monkeypatch.setattr(
            ownership.conv_db,
            "get_thread_auth_meta",
            create_autospec(
                ownership.conv_db.get_thread_auth_meta,
                spec_set=True,
                return_value=_own_thread_meta(workspace_id=ws_id),
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "get_latest_attempt",
            create_autospec(agent_tools.tl_db.get_latest_attempt, spec_set=True, return_value=None),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(agent_tools.tl_db.find_run_by_request_key, spec_set=True, return_value=None),
        )
        dispatch_mock = create_autospec(
            agent_tools._dispatch_thread_message_asgi,
            spec_set=True,
            side_effect=lambda **kw: (200, {"thread_id": kw["thread_id"], "run_id": str(uuid4())}),
        )
        monkeypatch.setattr(agent_tools, "_dispatch_thread_message_asgi", dispatch_mock)

        tokens = _bind()
        try:
            res_a = await env["server"].call_tool(
                "submit_research_task",
                {"prompt": "同一个问题", "thread_id": tid_a},
            )
            res_b = await env["server"].call_tool(
                "submit_research_task",
                {"prompt": "同一个问题", "thread_id": tid_b},
            )
            # Explicit idempotency key bound to tid_a, replayed against tid_b -> conflict.
            exp_a = await env["server"].call_tool(
                "submit_research_task",
                {"prompt": "显式幂等", "thread_id": tid_a, "idempotency_key": "same-key"},
            )
            exp_b = await env["server"].call_tool(
                "submit_research_task",
                {"prompt": "显式幂等", "thread_id": tid_b, "idempotency_key": "same-key"},
            )
        finally:
            _unbind(tokens)

        assert res_a.is_error is False
        assert res_b.is_error is False
        assert _decode(res_a)["task_id"] == tid_a
        assert _decode(res_b)["task_id"] == tid_b
        assert _decode(res_b)["deduplicated"] is False
        assert exp_a.is_error is False
        assert exp_b.is_error is True
        assert _decode(exp_b)["error"] == "conflict"


class TestCancelTask:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "outcome,expected_status",
        [
            ({"cancelled": True}, "cancelled"),
            ({"cancelled": False, "state": "already_finished"}, "nothing_running"),
            ({"cancelled": False, "state": "no_active_run"}, "nothing_running"),
            ({"cancelled": False, "state": "another_run_active"}, "another_run_active"),
        ],
    )
    async def test_cancel_own_mcp_run_statuses(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        outcome: dict[str, Any],
        expected_status: str,
    ) -> None:
        ws_id = str(uuid4())
        tid = str(uuid4())
        rid = str(uuid4())
        cancel_mock = create_autospec(
            agent_tools.cancel_workflow, spec_set=True, return_value=outcome
        )
        monkeypatch.setattr(
            ownership.conv_db,
            "get_thread_auth_meta",
            create_autospec(
                ownership.conv_db.get_thread_auth_meta,
                spec_set=True,
                return_value=_own_thread_meta(workspace_id=ws_id),
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "get_run",
            create_autospec(
                agent_tools.tl_db.get_run,
                spec_set=True,
                return_value={
                    "conversation_response_id": rid,
                    "conversation_thread_id": tid,
                    "user_id": "ext-user-1",
                    "metadata": {"turn_sender_token": "oauth"},
                },
            ),
        )
        monkeypatch.setattr(agent_tools, "cancel_workflow", cancel_mock)

        tokens = _bind()
        try:
            res = await env["server"].call_tool("cancel_task", {"task_id": tid, "run_id": rid})
        finally:
            _unbind(tokens)

        assert res.is_error is False
        body = _decode(res)
        assert body["status"] == expected_status
        cancel_mock.assert_awaited_once_with(tid, rid, by="agent")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "run_row",
        [
            None,
            {"conversation_response_id": "x", "conversation_thread_id": str(uuid4()), "user_id": "ext-user-1", "metadata": {"turn_sender_token": "oauth"}},
            {"conversation_response_id": "x", "conversation_thread_id": "SAME", "user_id": "other-user", "metadata": {"turn_sender_token": "oauth"}},
            {"conversation_response_id": "x", "conversation_thread_id": "SAME", "user_id": "ext-user-1", "metadata": {}},
            {"conversation_response_id": "x", "conversation_thread_id": "SAME", "user_id": "ext-user-1", "metadata": {"turn_sender_token": "computer"}},
        ],
    )
    async def test_cancel_rejects_foreign_or_non_mcp_run(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        run_row: dict[str, Any] | None,
    ) -> None:
        ws_id = str(uuid4())
        tid = str(uuid4())
        rid = str(uuid4())
        if isinstance(run_row, dict):
            run_row = dict(run_row)
            run_row["conversation_response_id"] = rid
            if run_row["conversation_thread_id"] == "SAME":
                run_row["conversation_thread_id"] = tid

        cancel_mock = create_autospec(agent_tools.cancel_workflow, spec_set=True)
        monkeypatch.setattr(
            ownership.conv_db,
            "get_thread_auth_meta",
            create_autospec(
                ownership.conv_db.get_thread_auth_meta,
                spec_set=True,
                return_value=_own_thread_meta(workspace_id=ws_id),
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "get_run",
            create_autospec(agent_tools.tl_db.get_run, spec_set=True, return_value=run_row),
        )
        monkeypatch.setattr(agent_tools, "cancel_workflow", cancel_mock)

        tokens = _bind()
        try:
            res = await env["server"].call_tool("cancel_task", {"task_id": tid, "run_id": rid})
        finally:
            _unbind(tokens)

        assert res.is_error is True
        assert _decode(res)["error"] == "not_found"
        cancel_mock.assert_not_awaited()


class TestPerRunReadTools:
    @pytest.mark.asyncio
    async def test_get_task_status_and_result_read_specific_old_run_and_preserve_interrupted(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ws_id = str(uuid4())
        tid = str(uuid4())
        old_rid = str(uuid4())
        new_rid = str(uuid4())
        runs = {
            old_rid: {
                "conversation_response_id": old_rid,
                "conversation_thread_id": tid,
                "status": "completed",
                "turn_index": 0,
                "created_at": datetime(2026, 12, 20, 1, 0, 0, tzinfo=timezone.utc),
                "completed_at": datetime(2026, 12, 20, 1, 1, 30, tzinfo=timezone.utc),
                "replay_facts": {"deliverables": [{"path": "reports/old.md", "size_bytes": 111}]},
            },
            new_rid: {
                "conversation_response_id": new_rid,
                "conversation_thread_id": tid,
                "status": "interrupted",
                "turn_index": 1,
                "created_at": datetime(2026, 12, 20, 2, 0, 0, tzinfo=timezone.utc),
                "completed_at": None,
                "replay_facts": {"deliverables": [{"path": "reports/new.md", "size_bytes": 222}]},
            },
        }
        texts = {old_rid: "旧回合完整答复内容。", new_rid: "新回合等待确认内容。"}

        monkeypatch.setattr(
            agent_tools,
            "require_thread_access",
            create_autospec(agent_tools.require_thread_access, spec_set=True, return_value="ext-user-1"),
        )
        monkeypatch.setattr(
            agent_tools.conv_db,
            "get_thread_by_id",
            create_autospec(
                agent_tools.conv_db.get_thread_by_id,
                spec_set=True,
                return_value={"conversation_thread_id": tid, "workspace_id": ws_id},
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "get_run",
            create_autospec(
                agent_tools.tl_db.get_run,
                spec_set=True,
                side_effect=lambda rid: runs.get(rid),
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "get_latest_attempt",
            create_autospec(
                agent_tools.tl_db.get_latest_attempt,
                spec_set=True,
                return_value=runs[new_rid],
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "read_thread_runtime_status",
            create_autospec(
                agent_tools.read_thread_runtime_status,
                spec_set=True,
                return_value={"status": "interrupted", "run_id": new_rid, "active_tasks": [], "progress": None},
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "read_committed_texts",
            create_autospec(
                agent_tools.read_committed_texts,
                spec_set=True,
                side_effect=lambda _tid, turns: CommittedTexts(
                    replies={k: texts[k] for k in turns if k in texts},
                    unread=frozenset(),
                ),
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "_thread_placement",
            create_autospec(
                agent_tools._thread_placement,
                spec_set=True,
                return_value=(None, (), None, ()),
            ),
        )

        tokens = _bind()
        try:
            old_st = _decode(await env["server"].call_tool("get_task_status", {"task_id": tid, "run_id": old_rid}))
            old_rs = _decode(await env["server"].call_tool("get_task_result", {"task_id": tid, "run_id": old_rid}))
            latest_st = _decode(await env["server"].call_tool("get_task_status", {"task_id": tid}))
            latest_rs = _decode(await env["server"].call_tool("get_task_result", {"task_id": tid}))
            wrong_rs = await env["server"].call_tool("get_task_result", {"task_id": tid, "run_id": str(uuid4())})
        finally:
            _unbind(tokens)

        assert old_st["run_id"] == old_rid
        assert old_st["status"] == "completed"
        assert old_st["elapsed_s"] == 90

        assert old_rs["run_id"] == old_rid
        assert old_rs["status"] == "completed"
        assert old_rs["answer_slice"] == "旧回合完整答复内容。"
        assert old_rs["deliverables"] == [{"path": "reports/old.md", "size_bytes": 111}]

        assert latest_st["run_id"] == new_rid
        assert latest_st["status"] == "interrupted"
        assert latest_rs["run_id"] == new_rid
        assert latest_rs["status"] == "interrupted"
        assert latest_rs["answer_slice"] == "新回合等待确认内容。"
        assert latest_rs["deliverables"] == [{"path": "reports/new.md", "size_bytes": 222}]

        assert wrong_rs.is_error is True
        assert _decode(wrong_rs)["error"] == "not_found"
