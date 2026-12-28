"""The Claude sign-in's callback: refusals with codes, and pastes that race."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import httpx
import pytest
from fastapi import HTTPException

from src.dalton.app import oauth_native as oauth_native_app
from src.server.app import oauth as oauth_app
from tests.unit.server.app.test_oauth_connect_flow import (  # noqa: F401 - _connection_locks is an autouse fixture
    _REQ,
    _cache,
    _connection_locks,
    _restarted,
)
from tests.unit.server.test_policy_own_access import DENY_ALL_OWN, _client, standing_under

def _claude_flow(state="state-1"):
    return json.dumps({"verifier": "verifier", "state": state})

@pytest.mark.asyncio
async def test_claude_callback_leaves_a_restarted_sign_in_alone():
    cache = _restarted(_claude_flow(), _claude_flow("newer-state"))
    store = AsyncMock()
    with patch.object(oauth_app, "store_tokens", store):
        with pytest.raises(HTTPException) as raised:
            await _claude(cache, "code#state-1")
    assert raised.value.error["code"] == "no_pending_flow"
    store.assert_not_awaited()


# --- Claude callback --------------------------------------------------------------


async def _claude(cache, callback_input, exchange=None):
    with (
        patch("src.utils.cache.redis_cache.get_cache_client", return_value=cache),
        patch.object(oauth_native_app, "claude_exchange_code", exchange or AsyncMock()),
    ):
        return await oauth_native_app.claude_callback(
            user_id="u1", body=oauth_native_app.ClaudeCallbackRequest(callback_input=callback_input)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored, callback_input, code",
    [
        (None, "code#state-1", "no_pending_flow"),
        (_claude_flow(), "garbage", "invalid_callback_input"),
        (_claude_flow(), "code#verifier", "state_mismatch"),
    ],
)
async def test_claude_callback_failures_have_codes(stored, callback_input, code):
    with pytest.raises(HTTPException) as raised:
        await _claude(_cache(stored), callback_input)
    assert raised.value.error["code"] == code
    assert raised.value.error["message"]


async def _two_pastes(store_result):
    flow, held = {"oauth:claude:u1": _claude_flow()}, set()
    cache = _cache(_claude_flow())
    cache.client.get = AsyncMock(side_effect=lambda k: flow.get(k))
    cache.client.set = AsyncMock(side_effect=lambda k, v, **_: flow.__setitem__(k, v))

    async def claim(key, value):
        return flow.pop(key, None) == value

    async def acquire(key, token, ttl_ms):
        if key in held:
            waiting.set()
            return False
        held.add(key)
        return True

    cache.claim = AsyncMock(side_effect=claim)
    cache.acquire_lock = AsyncMock(side_effect=acquire)
    cache.release_lock = AsyncMock(side_effect=lambda key, token: held.discard(key))
    exchanging, waiting, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def exchange(*_):
        exchanging.set()
        await release.wait()
        return MagicMock()

    exchange_mock = create_autospec(oauth_native_app.claude_exchange_code, side_effect=exchange)

    def paste():
        body = oauth_native_app.ClaudeCallbackRequest(callback_input="code#state-1")
        return asyncio.create_task(oauth_native_app.claude_callback(user_id="u1", body=body))

    # Patched once around both: patches the two tasks entered and left in
    # turn would restore each other's mocks rather than the originals.
    with (
        patch("src.utils.cache.redis_cache.get_cache_client", return_value=cache),
        patch.object(oauth_native_app, "claude_exchange_code", exchange_mock),
        patch.object(oauth_app, "store_tokens", create_autospec(oauth_app.store_tokens, side_effect=store_result)),
        patch.object(oauth_app, "connection_changed", AsyncMock()),
        # A reconnect: an earlier Claude connection is already stored.
        patch.object(oauth_app, "get_oauth_connection", AsyncMock(return_value={"account_id": "account-example"})),
    ):
        first = paste()
        await exchanging.wait()
        second = paste()
        blocked = asyncio.create_task(waiting.wait())
        await asyncio.wait({second, blocked}, return_when=asyncio.FIRST_COMPLETED)
        blocked.cancel()
        release.set()
        results = await asyncio.gather(first, second, return_exceptions=True)
    assert waiting.is_set(), "the second paste never waited for the first"
    exchange_mock.assert_awaited_once()
    return results


@pytest.mark.asyncio
async def test_a_second_paste_of_the_same_code_waits_and_answers_as_the_first():
    # The code is single-use: exchanged twice, the provider refuses the second
    # and a sign-in that worked would be reported as failed.
    assert await _two_pastes(None) == [{"success": True}, {"success": True}]


@pytest.mark.asyncio
async def test_a_second_paste_is_not_told_a_failed_save_worked():
    # A reconnect whose save failed leaves the old connection standing; the
    # waiting paste must not read that as its own sign-in having worked.
    first, second = await _two_pastes(RuntimeError("db down"))
    assert first.error["code"] == "save_failed"
    assert isinstance(second, HTTPException) and second.error["code"] == "no_pending_flow"


@pytest.mark.asyncio
async def test_a_paste_sent_again_after_it_connected_answers_as_it_did():
    # The first one cleared the sign-in's binding, so the check would refuse this one.
    cache = _cache()

    async def read(name: str):
        return {"oauth:claude:u1:saved": b"state-1"}.get(name)

    cache.client.get = read
    exchange = create_autospec(oauth_native_app.claude_exchange_code)
    with patch("src.dalton.personal_credentials.is_dalton_auth_enabled", return_value=True):
        assert await _claude(cache, "code#state-1", exchange) == {"success": True}
        with pytest.raises(HTTPException) as raised:
            await _claude(cache, "code#another-state", exchange)
    assert raised.value.status_code == 403
    exchange.assert_not_awaited()


@pytest.mark.asyncio
async def test_claude_exchange_outage_is_retryable():
    exchange = AsyncMock(side_effect=httpx.ConnectError("down", request=_REQ))
    with pytest.raises(HTTPException) as raised:
        await _claude(_cache(_claude_flow()), "code#state-1", exchange)
    assert raised.value.status_code == 502
    # Pages loaded before the code existed show ``detail`` as text.
    assert raised.value.detail == "Claude could not be reached. Try again."
    assert raised.value.error == {
        "code": "upstream_unavailable",
        "message": "Claude could not be reached. Try again.",
        "retryable": True,
    }


@pytest.mark.asyncio
async def test_a_claude_exchange_that_outlasts_its_deadline_is_retryable(monkeypatch):
    # httpx bounds each phase only; the whole exchange must end before the
    # callback's lease, or a second paste could spend the same code.
    monkeypatch.setattr(oauth_native_app, "_CALLBACK_DEADLINE_S", 0.05)

    async def trickle(*_):
        await asyncio.sleep(5)

    with pytest.raises(HTTPException) as raised:
        await _claude(_cache(_claude_flow()), "code#state-1", AsyncMock(side_effect=trickle))
    assert raised.value.error["code"] == "upstream_unavailable"
    assert raised.value.error["retryable"] is True


@pytest.mark.asyncio
async def test_a_policy_against_own_sign_ins_refuses_the_claude_one():
    with standing_under(DENY_ALL_OWN):
        async with await _client(oauth_native_app.router) as c:
            claude = await c.post("/api/v1/oauth/claude/initiate")
    assert claude.status_code == 403
    assert claude.json()["detail"]["rule"] == "own_model_access.subscriptions"
