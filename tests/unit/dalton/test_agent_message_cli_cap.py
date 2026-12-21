"""Tests for ``enforce_cli_pair_limit``: ``la threads send`` shares the pair limit."""

from __future__ import annotations

from typing import Any
from unittest.mock import create_autospec, patch

import pytest

from src.utils.cache import redis_cache
from fastapi import HTTPException
from starlette.requests import Request

from src.dalton.agent_message_cli_cap import enforce_cli_pair_limit
from src.dalton.automations import stop_notice_guard
from src.dalton.services import personal_integration_guard
from src.server.app.threads import messaging
from src.server.dependencies.principal import Principal
from src.server.models.chat import ChatRequest, ThreadOrigin
from src.server.services import agent_messages as svc
from src.tools.agent_messages.tool import _NOT_SENT

USER = "11111111-1111-1111-1111-111111111111"
THREAD_A = "22222222-2222-2222-2222-222222222222"
THREAD_B = "33333333-3333-3333-3333-333333333333"
WS = "55555555-5555-5555-5555-555555555555"


class _MemoryCacheClient:
    """In-memory Redis client supporting ``eval(_UNCOUNT, 1, key)``."""

    def __init__(self, values: dict[str, Any]) -> None:
        self._values = values

    async def eval(self, script: str, numkeys: int, key: str) -> int:
        assert numkeys == 1 and "DECR" in script and "DEL" in script
        left = int(self._values.get(key, 0)) - 1
        if left <= 0:
            self._values.pop(key, None)
        else:
            self._values[key] = left
        return left


class _MemoryCache:
    """In-memory cache double matching ``agent_messages`` Redis calls."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.client = _MemoryCacheClient(self.values)

    async def set(self, key: str, value: Any, ttl: int | None = None) -> bool:
        self.values[key] = value
        return True

    async def mget(self, keys: list[str], *, strict: bool = False) -> list[Any]:
        return [self.values.get(k) for k in keys]

    async def bump(self, key: str, ttl: int) -> int:
        self.values[key] = int(self.values.get(key, 0)) + 1
        return self.values[key]


@pytest.fixture
def memory_cache() -> Any:
    fake = _MemoryCache()
    getter = create_autospec(redis_cache.get_cache_client, return_value=fake)
    with patch("src.utils.cache.redis_cache.get_cache_client", getter):
        yield fake


def _thread(thread_id: str) -> dict[str, Any]:
    return {
        "thread_id": thread_id,
        "user_id": USER,
        "personal": True,
        "archived_at": None,
        "workspace_status": "active",
        "workspace_id": WS,
        "workspace_name": "Ws",
        "title": "t",
    }


@pytest.mark.asyncio
async def test_cli_origin_seventh_message_is_rejected_and_uncounted(
    memory_cache: _MemoryCache,
) -> None:
    origin = ThreadOrigin(type="agent", agent="cli", id=THREAD_A)
    expected_key = svc.pair_key(THREAD_A, "0", THREAD_B, "0")

    for expected_count in range(1, svc.PAIR_LIMIT + 1):
        await enforce_cli_pair_limit(origin, THREAD_B)
        assert memory_cache.values[expected_key] == expected_count

    with pytest.raises(HTTPException) as exc_info:
        await enforce_cli_pair_limit(origin, THREAD_B)

    err = exc_info.value
    assert err.status_code == 429
    assert err.detail == {
        "message": _NOT_SENT["loop_limit"].format(n=svc.PAIR_LIMIT),
        "type": "loop_limit",
        "limit": svc.PAIR_LIMIT,
    }
    # The rejected 7th attempt was rolled back.
    assert memory_cache.values[expected_key] == svc.PAIR_LIMIT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("origin", "target"),
    [
        pytest.param(None, THREAD_B, id="user-no-origin"),
        pytest.param(
            ThreadOrigin(type="agent", agent="chief_of_staff", id=THREAD_A),
            THREAD_B,
            id="chief-of-staff",
        ),
        pytest.param(
            ThreadOrigin(type="automation", id="auto-1"),
            THREAD_B,
            id="automation",
        ),
        pytest.param(
            ThreadOrigin(type="system", id="sys-1"),
            THREAD_B,
            id="system",
        ),
        pytest.param(
            ThreadOrigin(type="agent", agent="cli", id=None),
            THREAD_B,
            id="cli-without-thread-id",
        ),
        pytest.param(
            ThreadOrigin(type="agent", agent="cli", id=THREAD_A),
            None,
            id="new-thread-no-target",
        ),
        pytest.param(
            ThreadOrigin(type="agent", agent="cli", id=THREAD_A),
            THREAD_A,
            id="self-same-id",
        ),
        pytest.param(
            ThreadOrigin(type="agent", agent="cli", id=THREAD_A.upper()),
            THREAD_A.replace("-", ""),
            id="self-different-spelling",
        ),
    ],
)
async def test_non_cli_new_thread_and_self_origins_are_not_counted(
    memory_cache: _MemoryCache,
    origin: ThreadOrigin | None,
    target: str | None,
) -> None:
    await enforce_cli_pair_limit(origin, target)
    assert memory_cache.values == {}


@pytest.mark.asyncio
async def test_message_agent_and_cli_share_one_pair_counter(
    memory_cache: _MemoryCache,
) -> None:
    reads = {THREAD_A: _thread(THREAD_A), THREAD_B: _thread(THREAD_B)}
    read_thread = create_autospec(svc.db.read_thread, side_effect=lambda tid: reads.get(tid))
    written = create_autospec(svc.db.written, return_value=None)
    enq = create_autospec(svc.db.enqueue_agent_message, return_value="written")
    nudge = create_autospec(svc._nudge)
    is_home = create_autospec(svc.is_home_id, return_value=False)
    is_channel_bound = create_autospec(stop_notice_guard.is_channel_bound, return_value=False)
    dispatch_guard = create_autospec(
        personal_integration_guard.check_personal_thread_dispatch_allowed,
        return_value=(True, None),
    )

    with (
        patch.object(svc.db, "read_thread", read_thread),
        patch.object(svc.db, "written", written),
        patch.object(svc.db, "enqueue_agent_message", enq),
        patch.object(svc, "_nudge", nudge),
        patch.object(svc, "is_home_id", is_home),
        patch.object(stop_notice_guard, "is_channel_bound", is_channel_bound),
        patch.object(
            personal_integration_guard,
            "check_personal_thread_dispatch_allowed",
            dispatch_guard,
        ),
    ):
        # 3 sends via message_agent (A -> B)
        for idx in range(3):
            res = await svc.send(
                user_id=USER,
                sender_thread_id=THREAD_A,
                run_id=f"r-{idx}",
                target_thread_id=THREAD_B,
                text="hi",
                message_id=f"m-{idx}",
            )
            assert res.sent

        # 3 sends via la threads send (B -> A, reverse direction shares the key)
        cli_origin_b = ThreadOrigin(type="agent", agent="cli", id=THREAD_B)
        for _ in range(3):
            await enforce_cli_pair_limit(cli_origin_b, THREAD_A)

        key = svc.pair_key(THREAD_A, "0", THREAD_B, "0")
        assert memory_cache.values[key] == svc.PAIR_LIMIT

        # 7th via la threads send is refused and rolled back
        with pytest.raises(HTTPException) as exc_info:
            await enforce_cli_pair_limit(
                ThreadOrigin(type="agent", agent="cli", id=THREAD_A),
                THREAD_B,
            )
        assert exc_info.value.status_code == 429
        assert memory_cache.values[key] == svc.PAIR_LIMIT

        # 7th via message_agent is also refused
        res_7 = await svc.send(
            user_id=USER,
            sender_thread_id=THREAD_A,
            run_id="r-7",
            target_thread_id=THREAD_B,
            text="one more",
            message_id="m-7",
        )
        assert res_7.refusal == "loop_limit"
        assert memory_cache.values[key] == svc.PAIR_LIMIT

        # After user writes in either thread, both paths work again
        await svc.note_user_wrote(THREAD_A)
        await enforce_cli_pair_limit(cli_origin_b, THREAD_A)
        res_after = await svc.send(
            user_id=USER,
            sender_thread_id=THREAD_A,
            run_id="r-after",
            target_thread_id=THREAD_B,
            text="fresh",
            message_id="m-after",
        )
        assert res_after.sent


@pytest.mark.asyncio
async def test_redis_failure_allows_cli_send_like_message_agent() -> None:
    broken_cache = create_autospec(_MemoryCache, instance=True)
    broken_cache.mget.side_effect = RuntimeError("redis down")

    getter = create_autospec(redis_cache.get_cache_client, return_value=broken_cache)
    with patch("src.utils.cache.redis_cache.get_cache_client", getter):
        await enforce_cli_pair_limit(
            ThreadOrigin(type="agent", agent="cli", id=THREAD_A),
            THREAD_B,
        )


@pytest.mark.asyncio
async def test_admit_rejects_seventh_cli_turn_before_consuming_limit(
    memory_cache: _MemoryCache,
) -> None:
    principal = Principal(user_id=USER, auth="computer", computer_id="comp-1")
    req = Request({"type": "http", "method": "POST", "path": f"/api/v1/threads/{THREAD_B}/messages", "headers": []})
    body = ChatRequest(messages=[{"role": "user", "content": "ping"}])
    cli_origin = ThreadOrigin(type="agent", agent="cli", id=THREAD_A)
    limit = create_autospec(lambda _user_id: None)
    key = svc.pair_key(THREAD_A, "0", THREAD_B, "0")
    memory_cache.values[key] = svc.PAIR_LIMIT

    from src.dalton import maintenance_gate
    from src.dalton.services import purge_fence

    with (
        patch.object(
            maintenance_gate,
            "enforce_maintenance_admission_for_thread",
            create_autospec(maintenance_gate.enforce_maintenance_admission_for_thread),
        ),
        patch.object(
            purge_fence,
            "check_thread_not_purging_fast",
            create_autospec(purge_fence.check_thread_not_purging_fast),
        ),
        patch.object(
            messaging.cli_approval,
            "admit_turn",
            create_autospec(messaging.cli_approval.admit_turn, return_value=None),
        ),
        patch.object(
            messaging,
            "stamp_origin",
            create_autospec(
                messaging.stamp_origin,
                return_value=body.model_copy(update={"origin": cli_origin}),
            ),
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await messaging._admit(principal, req, body, THREAD_B, limit, from_path=True)

    assert exc_info.value.status_code == 429
    assert exc_info.value.detail["type"] == "loop_limit"
    assert memory_cache.values[key] == svc.PAIR_LIMIT
    limit.assert_not_called()
