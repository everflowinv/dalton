"""Unit tests for MCP gateway Step A: follow-up, cancel, per-run reads, and turn origin."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from mcp.server.mcpserver import MCPServer
from starlette.datastructures import Headers

from src.dalton.capabilities import CapabilityId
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
from src.server.services.automation_excerpt import RunAnswer
from src.server.services.thread_mutation import ThreadMutationRunner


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


def _patch_mutation_runner(
    monkeypatch: pytest.MonkeyPatch,
    *,
    is_mutating: bool = False,
) -> Any:
    runner = create_autospec(ThreadMutationRunner, instance=True, spec_set=True)
    runner.is_mutating.return_value = is_mutating
    monkeypatch.setattr(
        ThreadMutationRunner,
        "get_instance",
        create_autospec(
            ThreadMutationRunner.get_instance,
            spec_set=True,
            return_value=runner,
        ),
    )
    return runner


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    fake_redis = _FakeRedisClient()
    cache = _FakeCacheWrapper(fake_redis)
    monkeypatch.setenv("DALTON_PUBLIC_URL", "https://dalton.example.com")
    monkeypatch.setattr(
        guards,
        "get_cache_client",
        create_autospec(guards.get_cache_client, spec_set=True, return_value=cache),
    )
    monkeypatch.setattr(
        shared,
        "get_cache_client",
        create_autospec(shared.get_cache_client, spec_set=True, return_value=cache),
    )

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
    runner = _patch_mutation_runner(monkeypatch, is_mutating=False)

    server = MCPServer("dalton-test-step-a")
    agent_tools.register_agent_tools(server)
    agent_tools_more.register_more_agent_tools(server)
    return {
        "server": server,
        "redis": fake_redis,
        "audit": audit_mock,
        "mutation_runner": runner,
    }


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

        def _fake_create_thread(
            *,
            conversation_thread_id: str,
            workspace_id: str,
            current_status: str,
            title: str,
            platform: str,
            metadata: dict[str, Any],
            user_id: str,
            created_by: str,
        ) -> dict[str, Any]:
            return {
                "conversation_thread_id": conversation_thread_id,
                "workspace_id": workspace_id,
                "user_id": user_id,
            }

        monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "s" * 40)
        monkeypatch.setattr(
            shared,
            "get_asgi_app",
            create_autospec(shared.get_asgi_app, spec_set=True, return_value=mini_app),
        )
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
                side_effect=_fake_create_thread,
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools.tl_db.find_run_by_request_key,
                spec_set=True,
                return_value=None,
            ),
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

        chat_req = ChatRequest.model_validate(captured_bodies[0])
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/threads/x/messages",
            "headers": [(b"x-service-token", ("s" * 40).encode())],
        }
        raw_req = Request(scope)
        monkeypatch.setattr(
            threads_messaging,
            "is_server_request",
            create_autospec(
                threads_messaging.is_server_request,
                spec_set=True,
                return_value=True,
            ),
        )
        preserved = threads_messaging._client_body(chat_req, raw_req, user_id="ext-user-1")
        assert preserved.turn_sender_token == auth_kind

        service_principal = Principal(user_id="ext-user-1", auth="service")
        stamped = stamp_turn_sender_token(service_principal, preserved)
        assert stamped.turn_sender_token == auth_kind

        run_meta: dict[str, Any] = {}
        extra_cfg = apply_turn_origin_tags(run_meta, None, service_principal, stamped, raw_req)
        assert run_meta["turn_sender_token"] == auth_kind
        assert extra_cfg is not None and extra_cfg["turn_sender_token"] == auth_kind
        assert (
            is_user_started_turn({"configurable": extra_cfg, "metadata": {"origin": "user"}})
            is False
        )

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

        def _fake_create_thread(
            *,
            conversation_thread_id: str,
            workspace_id: str,
            current_status: str,
            title: str,
            platform: str,
            metadata: dict[str, Any],
            user_id: str,
            created_by: str,
        ) -> dict[str, Any]:
            return {
                "conversation_thread_id": conversation_thread_id,
                "workspace_id": workspace_id,
                "user_id": user_id,
            }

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
                agent_tools_more.tl_db.find_run_by_request_key,
                spec_set=True,
                return_value=None,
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
                side_effect=_fake_create_thread,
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
            create_autospec(
                agent_tools.tl_db.find_run_by_request_key,
                spec_set=True,
                return_value=None,
            ),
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
            create_autospec(
                ownership.conv_db.get_thread_auth_meta,
                spec_set=True,
                return_value=meta,
            ),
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
        "latest_status,mutating",
        [
            ("in_progress", False),
            ("interrupted", False),
            ("completed", True),
        ],
    )
    async def test_follow_up_busy_skips_daily_quota(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        latest_status: str,
        mutating: bool,
    ) -> None:
        ws_id = str(uuid4())
        tid = str(uuid4())
        quota_mock = create_autospec(guards._consume_task_daily_quota, spec_set=True)
        monkeypatch.setattr(guards, "_consume_task_daily_quota", quota_mock)
        env["mutation_runner"].is_mutating.return_value = mutating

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
        quota_mock.assert_not_awaited()
        assert not any(k.startswith("dalton:mcp:quota:task:") for k in env["redis"].store)

    @pytest.mark.asyncio
    async def test_concurrent_second_follow_up_returns_busy_before_quota(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ws_id = str(uuid4())
        tid = str(uuid4())
        state: dict[str, str] = {"status": "completed"}
        first_entered_dispatch = asyncio.Event()
        allow_first_finish = asyncio.Event()

        real_consume = guards._consume_task_daily_quota
        consume_calls = 0

        async def _counting_consume(
            redis_client: Any,
            *,
            user_id: str,
            user_tier: str,
        ) -> None:
            nonlocal consume_calls
            consume_calls += 1
            await real_consume(redis_client, user_id=user_id, user_tier=user_tier)

        async def _slow_dispatch(
            *,
            thread_id: str,
            workspace_id: str,
            user_id: str,
            prompt: str,
            request_key: str,
            turn_sender_token: str | None = None,
        ) -> tuple[int, dict[str, Any]]:
            first_entered_dispatch.set()
            await allow_first_finish.wait()
            state["status"] = "in_progress"
            return 200, {"thread_id": thread_id, "run_id": str(uuid4())}

        monkeypatch.setattr(
            guards,
            "_consume_task_daily_quota",
            create_autospec(guards._consume_task_daily_quota, spec_set=True, side_effect=_counting_consume),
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
                side_effect=lambda _tid: {
                    "conversation_response_id": str(uuid4()),
                    "status": state["status"],
                },
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools.tl_db.find_run_by_request_key,
                spec_set=True,
                return_value=None,
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "_dispatch_thread_message_asgi",
            create_autospec(
                agent_tools._dispatch_thread_message_asgi,
                spec_set=True,
                side_effect=_slow_dispatch,
            ),
        )

        tokens = _bind()
        try:
            task1 = asyncio.create_task(
                env["server"].call_tool(
                    "submit_research_task",
                    {"prompt": "第一条追问", "thread_id": tid},
                )
            )
            await first_entered_dispatch.wait()
            task2 = asyncio.create_task(
                env["server"].call_tool(
                    "submit_research_task",
                    {"prompt": "第二条并发追问", "thread_id": tid},
                )
            )
            await asyncio.sleep(0.05)
            allow_first_finish.set()
            res1, res2 = await asyncio.gather(task1, task2)
        finally:
            _unbind(tokens)

        assert res1.is_error is False
        assert res2.is_error is True
        assert _decode(res2)["error"] == "busy"
        assert consume_calls == 1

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
            create_autospec(
                agent_tools.tl_db.get_latest_attempt,
                spec_set=True,
                return_value=None,
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools.tl_db.find_run_by_request_key,
                spec_set=True,
                return_value=None,
            ),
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
        from src.server.database.conversation import threads_write

        delete_mock = create_autospec(
            threads_write.delete_unused_thread, spec_set=True, return_value=True
        )
        monkeypatch.setattr(threads_write, "delete_unused_thread", delete_mock)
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
                return_value=None,
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools.tl_db.find_run_by_request_key,
                spec_set=True,
                return_value=None,
            ),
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
    async def test_implicit_and_explicit_idempotency_include_thread_id(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ws_id = str(uuid4())
        tid_a = str(uuid4())
        tid_b = str(uuid4())

        async def _fake_dispatch(
            *,
            thread_id: str,
            workspace_id: str,
            user_id: str,
            prompt: str,
            request_key: str,
            turn_sender_token: str | None = None,
        ) -> tuple[int, dict[str, Any]]:
            return 200, {"thread_id": thread_id, "run_id": str(uuid4())}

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
                return_value=None,
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools.tl_db.find_run_by_request_key,
                spec_set=True,
                return_value=None,
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "_dispatch_thread_message_asgi",
            create_autospec(
                agent_tools._dispatch_thread_message_asgi,
                spec_set=True,
                side_effect=_fake_dispatch,
            ),
        )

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
            # Same explicit idempotency key on two different threads -> isolated, both succeed.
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
        assert exp_b.is_error is False
        assert _decode(exp_a)["task_id"] == tid_a
        assert _decode(exp_b)["task_id"] == tid_b
        assert _decode(exp_a)["deduplicated"] is False
        assert _decode(exp_b)["deduplicated"] is False

        # New-thread explicit key format stays unchanged (no thread_id segment).
        new_rk = agent_tools._compute_request_key(
            user_id="ext-user-1",
            tool_name="submit_research_task",
            idempotency_key="same-key",
            implicit_parts=(),
        )
        follow_rk_a = agent_tools._compute_request_key(
            user_id="ext-user-1",
            tool_name="submit_research_task",
            idempotency_key="same-key",
            implicit_parts=(),
            thread_id=tid_a,
        )
        follow_rk_b = agent_tools._compute_request_key(
            user_id="ext-user-1",
            tool_name="submit_research_task",
            idempotency_key="same-key",
            implicit_parts=(),
            thread_id=tid_b,
        )
        assert len({new_rk, follow_rk_a, follow_rk_b}) == 3

    @pytest.mark.asyncio
    async def test_new_task_key_t_colon_k_does_not_collide_with_follow_up_key_k(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ws_id = str(uuid4())
        tid = str(uuid4())
        dispatched_keys: list[tuple[str, str]] = []

        async def _fake_dispatch(
            *,
            thread_id: str,
            workspace_id: str,
            user_id: str,
            prompt: str,
            request_key: str,
            turn_sender_token: str | None = None,
        ) -> tuple[int, dict[str, Any]]:
            dispatched_keys.append((thread_id, request_key))
            return 200, {"thread_id": thread_id, "run_id": str(uuid4())}

        def _fake_create_thread(
            *,
            conversation_thread_id: str,
            workspace_id: str,
            current_status: str,
            title: str,
            platform: str,
            metadata: dict[str, Any],
            user_id: str,
            created_by: str,
        ) -> dict[str, Any]:
            return {
                "conversation_thread_id": conversation_thread_id,
                "workspace_id": workspace_id,
                "user_id": user_id,
            }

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
                side_effect=_fake_create_thread,
            ),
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
                return_value=None,
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "find_run_by_request_key",
            create_autospec(
                agent_tools.tl_db.find_run_by_request_key,
                spec_set=True,
                return_value=None,
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "_dispatch_thread_message_asgi",
            create_autospec(
                agent_tools._dispatch_thread_message_asgi,
                spec_set=True,
                side_effect=_fake_dispatch,
            ),
        )

        tokens = _bind()
        try:
            new_res = await env["server"].call_tool(
                "submit_research_task",
                {"prompt": "新建任务", "idempotency_key": f"{tid}:k"},
            )
            follow_res = await env["server"].call_tool(
                "submit_research_task",
                {"prompt": "向 T 追问", "thread_id": tid, "idempotency_key": "k"},
            )
        finally:
            _unbind(tokens)

        assert new_res.is_error is False
        assert follow_res.is_error is False
        assert len(dispatched_keys) == 2
        assert dispatched_keys[0][1] != dispatched_keys[1][1]
        assert dispatched_keys[1][0] == tid
        assert _decode(follow_res)["deduplicated"] is False


class TestCancelTask:
    @pytest.mark.asyncio
    async def test_cancel_in_progress_run_calls_cancel_workflow(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ws_id = str(uuid4())
        tid = str(uuid4())
        rid_a = str(uuid4())
        cancel_mock = create_autospec(
            agent_tools.cancel_workflow, spec_set=True, return_value={"cancelled": True}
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
                    "conversation_response_id": rid_a,
                    "conversation_thread_id": tid,
                    "user_id": "ext-user-1",
                    "status": "in_progress",
                    "metadata": {"turn_sender_token": "oauth"},
                },
            ),
        )
        monkeypatch.setattr(agent_tools, "cancel_workflow", cancel_mock)

        tokens = _bind()
        try:
            res = await env["server"].call_tool("cancel_task", {"task_id": tid, "run_id": rid_a})
        finally:
            _unbind(tokens)

        assert res.is_error is False
        assert _decode(res)["status"] == "cancelled"
        cancel_mock.assert_awaited_once_with(tid, rid_a, by="agent")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "active_row,expected_status",
        [
            (None, "nothing_running"),
            ("OTHER", "another_run_active"),
        ],
    )
    async def test_cancel_finished_run_skips_cancel_workflow(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        active_row: str | None,
        expected_status: str,
    ) -> None:
        ws_id = str(uuid4())
        tid = str(uuid4())
        rid_a = str(uuid4())
        rid_b = str(uuid4())
        cancel_mock = create_autospec(agent_tools.cancel_workflow, spec_set=True)
        active_payload = (
            {"conversation_response_id": rid_b, "conversation_thread_id": tid, "status": "in_progress"}
            if active_row == "OTHER"
            else None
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
                    "conversation_response_id": rid_a,
                    "conversation_thread_id": tid,
                    "user_id": "ext-user-1",
                    "status": "completed",
                    "metadata": {"turn_sender_token": "oauth"},
                },
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "get_active_run",
            create_autospec(
                agent_tools.tl_db.get_active_run,
                spec_set=True,
                return_value=active_payload,
            ),
        )
        monkeypatch.setattr(agent_tools, "cancel_workflow", cancel_mock)

        tokens = _bind()
        try:
            res = await env["server"].call_tool("cancel_task", {"task_id": tid, "run_id": rid_a})
        finally:
            _unbind(tokens)

        assert res.is_error is False
        body = _decode(res)
        assert body["status"] == expected_status
        assert body["cancelled"] is False
        cancel_mock.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "active_row,expected_status",
        [
            (None, "nothing_running"),
            ("OTHER", "another_run_active"),
        ],
    )
    async def test_cancel_race_checks_active_run_when_workflow_returns_not_cancelled(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        active_row: str | None,
        expected_status: str,
    ) -> None:
        ws_id = str(uuid4())
        tid = str(uuid4())
        rid_a = str(uuid4())
        rid_b = str(uuid4())
        active_payload = (
            {"conversation_response_id": rid_b, "conversation_thread_id": tid, "status": "in_progress"}
            if active_row == "OTHER"
            else None
        )
        cancel_mock = create_autospec(
            agent_tools.cancel_workflow,
            spec_set=True,
            return_value={"cancelled": False, "state": "already_finished"},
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
                    "conversation_response_id": rid_a,
                    "conversation_thread_id": tid,
                    "user_id": "ext-user-1",
                    "status": "in_progress",
                    "metadata": {"turn_sender_token": "pat"},
                },
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "get_active_run",
            create_autospec(
                agent_tools.tl_db.get_active_run,
                spec_set=True,
                return_value=active_payload,
            ),
        )
        monkeypatch.setattr(agent_tools, "cancel_workflow", cancel_mock)

        tokens = _bind()
        try:
            res = await env["server"].call_tool("cancel_task", {"task_id": tid, "run_id": rid_a})
        finally:
            _unbind(tokens)

        assert res.is_error is False
        assert _decode(res)["status"] == expected_status
        cancel_mock.assert_awaited_once_with(tid, rid_a, by="agent")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "run_row",
        [
            None,
            {"conversation_response_id": "x", "conversation_thread_id": "OTHER", "user_id": "ext-user-1", "status": "in_progress", "metadata": {"turn_sender_token": "oauth"}},
            {"conversation_response_id": "x", "conversation_thread_id": "SAME", "user_id": "other-user", "status": "in_progress", "metadata": {"turn_sender_token": "oauth"}},
            {"conversation_response_id": "x", "conversation_thread_id": "SAME", "user_id": "ext-user-1", "status": "in_progress", "metadata": {}},
            {"conversation_response_id": "x", "conversation_thread_id": "SAME", "user_id": "ext-user-1", "status": "in_progress", "metadata": {"turn_sender_token": "computer"}},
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
        other_tid = str(uuid4())
        rid = str(uuid4())
        if isinstance(run_row, dict):
            run_row = dict(run_row)
            run_row["conversation_response_id"] = rid
            if run_row["conversation_thread_id"] == "SAME":
                run_row["conversation_thread_id"] = tid
            elif run_row["conversation_thread_id"] == "OTHER":
                run_row["conversation_thread_id"] = other_tid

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

    @pytest.mark.asyncio
    async def test_cancel_rejects_missing_and_invalid_uuids(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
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
        tokens = _bind()
        try:
            missing_rid = await env["server"].call_tool("cancel_task", {"task_id": tid, "run_id": ""})
            bad_rid = await env["server"].call_tool("cancel_task", {"task_id": tid, "run_id": "not-a-uuid"})
            bad_tid = await env["server"].call_tool("cancel_task", {"task_id": "bad-tid", "run_id": str(uuid4())})
        finally:
            _unbind(tokens)

        assert missing_rid.is_error is True and _decode(missing_rid)["error"] == "invalid_argument"
        assert bad_rid.is_error is True and _decode(bad_rid)["error"] == "not_found"
        assert bad_tid.is_error is True and _decode(bad_tid)["error"] == "not_found"


class TestPerRunReadTools:
    @pytest.mark.asyncio
    async def test_read_same_turn_index_retry_uses_run_id_and_real_turn_deliverables(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ws_id = str(uuid4())
        tid = str(uuid4())
        other_tid = str(uuid4())
        old_rid = str(uuid4())
        new_rid = str(uuid4())
        other_rid = str(uuid4())
        runs = {
            old_rid: {
                "conversation_response_id": old_rid,
                "conversation_thread_id": tid,
                "status": "completed",
                "turn_index": 0,
                "run_seq": 1,
                "created_at": datetime(2026, 12, 20, 1, 0, 0, tzinfo=timezone.utc),
                "completed_at": datetime(2026, 12, 20, 1, 1, 30, tzinfo=timezone.utc),
                "metadata": {
                    "turn_deliverables": [
                        {
                            "workspace_id": ws_id,
                            "path": "reports/old.md",
                            "size": 111,
                            "sha256": "aaa",
                            "stamp": {},
                            "stamp_settled": True,
                        }
                    ]
                },
                "replay_facts": {"deliverables": [{"path": "reports/wrong.md", "size_bytes": 999}]},
            },
            # Retried run sharing the exact same turn_index=0 with higher run_seq.
            new_rid: {
                "conversation_response_id": new_rid,
                "conversation_thread_id": tid,
                "status": "interrupted",
                "turn_index": 0,
                "run_seq": 2,
                "created_at": datetime(2026, 12, 20, 2, 0, 0, tzinfo=timezone.utc),
                "completed_at": None,
                "metadata": {
                    "turn_deliverables": [
                        {
                            "workspace_id": ws_id,
                            "path": "reports/new.md",
                            "size": 222,
                            "sha256": "bbb",
                            "stamp": {},
                            "stamp_settled": True,
                        }
                    ]
                },
            },
            other_rid: {
                "conversation_response_id": other_rid,
                "conversation_thread_id": other_tid,
                "status": "completed",
                "turn_index": 0,
                "run_seq": 1,
                "created_at": datetime(2026, 12, 20, 3, 0, 0, tzinfo=timezone.utc),
                "completed_at": datetime(2026, 12, 20, 3, 1, 0, tzinfo=timezone.utc),
                "metadata": {},
            },
        }
        answers = {old_rid: "旧回合自己的正文。", new_rid: "新回合等待确认内容。"}

        async def _fake_superseded(thread_id: str, run: dict[str, Any]) -> bool:
            return any(
                r["conversation_thread_id"] == thread_id
                and r["turn_index"] == run["turn_index"]
                and r["run_seq"] > run["run_seq"]
                for r in runs.values()
            )

        monkeypatch.setattr(
            agent_tools,
            "_is_run_superseded_by_retry",
            create_autospec(
                agent_tools._is_run_superseded_by_retry,
                spec_set=True,
                side_effect=_fake_superseded,
            ),
        )

        monkeypatch.setattr(
            agent_tools,
            "require_thread_access",
            create_autospec(
                agent_tools.require_thread_access,
                spec_set=True,
                return_value="ext-user-1",
            ),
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
                return_value={
                    "status": "interrupted",
                    "run_id": new_rid,
                    "active_tasks": [],
                    "progress": None,
                },
            ),
        )
        run_answer_mock = create_autospec(
            agent_tools.read_run_answer,
            spec_set=True,
            side_effect=lambda _tid, rid: RunAnswer(text=answers.get(rid)),
        )
        monkeypatch.setattr(agent_tools, "read_run_answer", run_answer_mock)
        cap_on = create_autospec(
            agent_tools.has_capability,
            spec_set=True,
            side_effect=lambda cap: cap == CapabilityId.CHANNEL_GATEWAY,
        )
        monkeypatch.setattr(agent_tools, "has_capability", cap_on)

        tokens = _bind()
        try:
            old_st = _decode(
                await env["server"].call_tool("get_task_status", {"task_id": tid, "run_id": old_rid})
            )
            old_rs = _decode(
                await env["server"].call_tool("get_task_result", {"task_id": tid, "run_id": old_rid})
            )
            latest_st = _decode(await env["server"].call_tool("get_task_status", {"task_id": tid}))
            latest_rs = _decode(await env["server"].call_tool("get_task_result", {"task_id": tid}))
            wrong_st = await env["server"].call_tool(
                "get_task_status", {"task_id": tid, "run_id": other_rid}
            )
            wrong_rs = await env["server"].call_tool(
                "get_task_result", {"task_id": tid, "run_id": other_rid}
            )
        finally:
            _unbind(tokens)

        assert old_st["run_id"] == old_rid
        assert old_st["status"] == "completed"
        assert old_st["elapsed_s"] == 90

        assert old_rs["run_id"] == old_rid
        assert old_rs["status"] == "completed"
        assert old_rs["superseded_by_retry"] is True
        assert old_rs["answer_slice"] == ""
        assert "deliverables" not in old_rs

        assert latest_st["run_id"] == new_rid
        assert latest_st["status"] == "interrupted"
        assert latest_rs["run_id"] == new_rid
        assert latest_rs["status"] == "interrupted"
        assert latest_rs.get("superseded_by_retry") is None
        assert latest_rs["answer_slice"] == "新回合等待确认内容。"
        assert latest_rs["deliverables"] == [{"path": "reports/new.md", "size_bytes": 222}]
        run_answer_mock.assert_awaited_once_with(tid, new_rid)

        assert wrong_st.is_error is True and _decode(wrong_st)["error"] == "not_found"
        assert wrong_rs.is_error is True and _decode(wrong_rs)["error"] == "not_found"

    @pytest.mark.asyncio
    async def test_get_task_result_omits_deliverables_when_channel_gateway_off(
        self,
        env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ws_id = str(uuid4())
        tid = str(uuid4())
        rid = str(uuid4())
        monkeypatch.setattr(
            agent_tools,
            "require_thread_access",
            create_autospec(
                agent_tools.require_thread_access,
                spec_set=True,
                return_value="ext-user-1",
            ),
        )
        monkeypatch.setattr(
            agent_tools.tl_db,
            "get_latest_attempt",
            create_autospec(
                agent_tools.tl_db.get_latest_attempt,
                spec_set=True,
                return_value={
                    "conversation_response_id": rid,
                    "conversation_thread_id": tid,
                    "status": "completed",
                    "turn_index": 0,
                    "metadata": {
                        "turn_deliverables": [
                            {"workspace_id": ws_id, "path": "reports/x.md", "size": 50}
                        ]
                    },
                },
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "read_run_answer",
            create_autospec(
                agent_tools.read_run_answer,
                spec_set=True,
                return_value=RunAnswer(text="独立核心版答复正文。"),
            ),
        )
        monkeypatch.setattr(
            agent_tools,
            "has_capability",
            create_autospec(agent_tools.has_capability, spec_set=True, return_value=False),
        )

        tokens = _bind()
        try:
            rs = _decode(await env["server"].call_tool("get_task_result", {"task_id": tid}))
        finally:
            _unbind(tokens)

        assert rs["answer_slice"] == "独立核心版答复正文。"
        assert "deliverables" not in rs
