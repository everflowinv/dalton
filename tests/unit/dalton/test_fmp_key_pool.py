"""Unit tests for FMP multi-key pool selection, failover, and exhaustion recovery."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest

from src.dalton import fmp_key_pool
from src.dalton.deployment_credentials import snapshot as dc_snapshot
from src.data_client import fmp as fmp_pkg
from src.data_client.fmp import fmp_client as fmp_mod
from src.data_client.fmp.fmp_client import (
    FMPClient,
    FMPRequestError,
    FmpQuotaExhausted,
    acquire_active_fmp_client_with_quota,
    fmp_key_fingerprint,
    quota_marker_reset,
)
from src.server.services.setup_settings import environment as setup_env


class _InMemoryRedis:
    """Minimal async Redis double matching the get/set methods used by _quota_store()."""

    def __init__(self) -> None:
        self.store: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.store.get(key)

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        _ = ttl
        self.store[key] = value


class _FailingRedis:
    """Async Redis double whose get/set always fail to simulate an outage."""

    async def get(self, key: str) -> Any:
        _ = key
        raise RuntimeError("redis down")

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        _ = (key, value, ttl)
        raise RuntimeError("redis down")


@pytest.fixture(autouse=True)
def _reset_fmp_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    for idx in range(1, 20):
        name = "FMP_API_KEY" if idx == 1 else f"FMP_API_KEY_{idx}"
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(setup_env, "_at_start", {})
    monkeypatch.setattr(fmp_mod, "_BACKOFF_S", 0)
    dc_snapshot.reset_active_snapshot_for_test()
    fmp_pkg._fmp_client = None
    yield
    dc_snapshot.reset_active_snapshot_for_test()
    fmp_pkg._fmp_client = None


def _set_saved_keys(*keys: str) -> None:
    rows = {("FMP_API_KEY" if i == 1 else f"FMP_API_KEY_{i}"): k for i, k in enumerate(keys, 1)}
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, rows))


def _install_transport(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    real_cls = httpx.AsyncClient
    transport = httpx.MockTransport(handler)

    def _build_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        _ = args
        return real_cls(transport=transport, event_hooks=kwargs.get("event_hooks"))

    monkeypatch.setattr(httpx, "AsyncClient", _build_client)


def _install_redis(monkeypatch: pytest.MonkeyPatch, store: Any) -> Any:
    monkeypatch.setattr(
        fmp_mod,
        "_quota_store",
        create_autospec(fmp_mod._quota_store, return_value=store),
    )
    return store


def _ok_quote(price: float = 195.0) -> httpx.Response:
    return httpx.Response(200, json=[{"symbol": "AAPL", "price": price}])


def _future_reset(seconds: int) -> datetime:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).replace(microsecond=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("exhaust_mode", ["429", "limit_reach_200"])
async def test_first_key_exhausted_switches_in_same_call_and_sticks_next_call(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exhaust_mode: str,
) -> None:
    key_1 = "fmp-secret-key-one-aaaa"
    key_2 = "fmp-secret-key-two-bbbb"
    _set_saved_keys(key_1, key_2)
    _install_redis(monkeypatch, _InMemoryRedis())

    sent_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_keys.append(request.headers["apikey"])
        if request.headers["apikey"] == key_1:
            if exhaust_mode == "429":
                return httpx.Response(429, json={"Error Message": "Too Many Requests"})
            return httpx.Response(200, json={"Error Message": "Limit Reach. Upgrade plan."})
        return _ok_quote(210.0)

    _install_transport(monkeypatch, handler)
    caplog.set_level(logging.INFO, logger=fmp_mod.__name__)

    client = await fmp_pkg.get_fmp_client()
    data1 = await client.get_quote("AAPL")
    assert data1 == [{"symbol": "AAPL", "price": 210.0}]
    assert sent_keys == [key_1, key_2]

    # The log names the key each request spent, never the key itself.
    spent = [m.rsplit("key_fp=", 1)[1] for r in caplog.records if (m := r.getMessage()).startswith("fmp.request |")]
    assert spent == [fmp_key_fingerprint(key_1), fmp_key_fingerprint(key_2)]
    assert key_1 not in caplog.text
    assert key_2 not in caplog.text

    # Next call goes straight to key_2 without retrying key_1.
    client2 = await fmp_pkg.get_fmp_client()
    data2 = await client2.get_quote("MSFT")
    assert data2 == [{"symbol": "AAPL", "price": 210.0}]
    assert sent_keys == [key_1, key_2, key_2]


@pytest.mark.asyncio
async def test_redis_marker_on_first_key_skips_first_key_without_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key_1 = "fmp-redis-marked-key-1"
    key_2 = "fmp-redis-marked-key-2"
    _set_saved_keys(key_1, key_2)

    redis_double = _InMemoryRedis()
    redis_double.store[f"fmp:quota_exhausted:{fmp_key_fingerprint(key_1)}"] = {
        "status": 429,
        "reset_at": _future_reset(3600).isoformat(),
    }
    _install_redis(monkeypatch, redis_double)

    sent_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_keys.append(request.headers["apikey"])
        return _ok_quote(300.0)

    _install_transport(monkeypatch, handler)

    client = await fmp_pkg.get_fmp_client()
    assert await client.get_quote("AAPL") == [{"symbol": "AAPL", "price": 300.0}]
    assert sent_keys == [key_2]


@pytest.mark.asyncio
async def test_all_three_keys_429_raises_earliest_reset_and_next_call_makes_zero_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = ("fmp-three-1", "fmp-three-2", "fmp-three-3")
    _set_saved_keys(*keys)
    _install_redis(monkeypatch, _InMemoryRedis())

    r1 = _future_reset(3 * 3600)
    r2 = _future_reset(1 * 3600)
    r3 = _future_reset(2 * 3600)
    resets = {keys[0]: r1, keys[1]: r2, keys[2]: r3}
    sent_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        api_key = request.headers["apikey"]
        sent_keys.append(api_key)
        return httpx.Response(
            429,
            headers={"X-RateLimit-Reset": str(resets[api_key].timestamp())},
            json={"Error Message": "Limit Reach"},
        )

    _install_transport(monkeypatch, handler)

    client = await fmp_pkg.get_fmp_client()
    with pytest.raises(FmpQuotaExhausted) as exc1:
        await client.get_quote("AAPL")

    assert sent_keys == list(keys)
    assert exc1.value.reset_at == r2

    # Subsequent call fails immediately with 0 HTTP requests and same earliest reset.
    sent_keys.clear()
    client2 = await fmp_pkg.get_fmp_client()
    with pytest.raises(FmpQuotaExhausted) as exc2:
        await client2.get_quote("AAPL")

    assert sent_keys == []
    assert exc2.value.reset_at == r2


@pytest.mark.asyncio
async def test_ten_keys_with_first_nine_exhausted_uses_tenth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = tuple(f"fmp-ten-key-{i:02d}" for i in range(1, 11))
    _set_saved_keys(*keys)
    _install_redis(monkeypatch, _InMemoryRedis())

    sent_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        api_key = request.headers["apikey"]
        sent_keys.append(api_key)
        if api_key != keys[9]:
            return httpx.Response(429, json={"Error Message": "Limit Reach"})
        return _ok_quote(999.0)

    _install_transport(monkeypatch, handler)

    client = await fmp_pkg.get_fmp_client()
    data = await client.get_quote("AAPL")
    assert data == [{"symbol": "AAPL", "price": 999.0}]
    assert sent_keys == list(keys)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 402, 403, 500])
async def test_non_quota_errors_do_not_switch_keys(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    key_1 = "fmp-noswitch-1"
    key_2 = "fmp-noswitch-2"
    _set_saved_keys(key_1, key_2)
    _install_redis(monkeypatch, _InMemoryRedis())

    sent_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_keys.append(request.headers["apikey"])
        return httpx.Response(status, text="error")

    _install_transport(monkeypatch, handler)

    client = await fmp_pkg.get_fmp_client()
    with pytest.raises(FMPRequestError) as exc:
        await client.get_quote("AAPL")

    assert exc.value.status_code == status
    assert set(sent_keys) == {key_1}
    assert dc_snapshot.resolve_fmp_api_key() == key_1


def test_expired_reset_returns_to_first_key(monkeypatch: pytest.MonkeyPatch) -> None:
    key_1 = "fmp-expire-1"
    key_2 = "fmp-expire-2"
    _set_saved_keys(key_1, key_2)

    base = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)

    class _Clock(datetime):
        current = base

        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return cls.current if tz is not None else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(fmp_key_pool, "datetime", _Clock)
    fmp_key_pool.note_exhausted(fmp_key_fingerprint(key_1), base + timedelta(minutes=10))
    assert dc_snapshot.resolve_fmp_api_key() == key_2

    _Clock.current = base + timedelta(minutes=11)
    assert dc_snapshot.resolve_fmp_api_key() == key_1


@pytest.mark.asyncio
async def test_single_key_and_explicit_api_key_keep_existing_behavior(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key_1 = "fmp-single-1"
    key_2 = "fmp-explicit-2"
    _set_saved_keys(key_1)
    redis_double = _install_redis(monkeypatch, _InMemoryRedis())

    sent_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_keys.append(request.headers["apikey"])
        return httpx.Response(429, json={"Error Message": "Limit Reach"})

    _install_transport(monkeypatch, handler)

    # Single configured key: raises after 1 request, resolve_fmp_api_key still returns key_1.
    single_client = await fmp_pkg.get_fmp_client()
    with pytest.raises(FmpQuotaExhausted):
        await single_client.get_quote("AAPL")
    assert sent_keys == [key_1]
    assert dc_snapshot.resolve_fmp_api_key() == key_1

    # Explicit api_key with a 2-key pool: does NOT switch.
    fmp_key_pool._exhausted.clear()
    redis_double.store.clear()
    _set_saved_keys(key_1, key_2)
    sent_keys.clear()
    explicit = FMPClient(api_key=key_1)
    try:
        with pytest.raises(FmpQuotaExhausted):
            await explicit.get_quote("AAPL")
    finally:
        await explicit.close()
    assert sent_keys == [key_1]


@pytest.mark.asyncio
async def test_preflight_and_parameterless_quota_check_allow_second_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key_1 = "fmp-preflight-1"
    key_2 = "fmp-preflight-2"
    _set_saved_keys(key_1, key_2)

    r1 = _future_reset(7200)
    r2 = _future_reset(1800)
    redis_double = _InMemoryRedis()
    redis_double.store[f"fmp:quota_exhausted:{fmp_key_fingerprint(key_1)}"] = {
        "status": 429,
        "reset_at": r1.isoformat(),
    }
    _install_redis(monkeypatch, redis_double)

    assert await quota_marker_reset() is None
    active = await acquire_active_fmp_client_with_quota()
    assert active._key_fp == fmp_key_fingerprint(key_2)

    # Now exhaust key_2 with an earlier reset -> both preflight & quota_marker_reset report r2.
    redis_double.store[f"fmp:quota_exhausted:{fmp_key_fingerprint(key_2)}"] = {
        "status": 429,
        "reset_at": r2.isoformat(),
    }
    assert await quota_marker_reset() == r2
    with pytest.raises(FmpQuotaExhausted) as exc:
        await acquire_active_fmp_client_with_quota()
    assert exc.value.reset_at == r2


@pytest.mark.asyncio
@pytest.mark.parametrize("redis_mode", ["none", "raising"])
async def test_switches_when_redis_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    redis_mode: str,
) -> None:
    key_1 = "fmp-noredis-1"
    key_2 = "fmp-noredis-2"
    _set_saved_keys(key_1, key_2)
    _install_redis(monkeypatch, None if redis_mode == "none" else _FailingRedis())

    sent_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_keys.append(request.headers["apikey"])
        if request.headers["apikey"] == key_1:
            return httpx.Response(429, json={"Error Message": "Limit Reach"})
        return _ok_quote(123.0)

    _install_transport(monkeypatch, handler)

    client = await fmp_pkg.get_fmp_client()
    data = await client.get_quote("AAPL")
    assert data == [{"symbol": "AAPL", "price": 123.0}]
    assert sent_keys == [key_1, key_2]

    # Subsequent call goes directly to key_2 without touching key_1.
    client2 = await fmp_pkg.get_fmp_client()
    await client2.get_quote("MSFT")
    assert sent_keys == [key_1, key_2, key_2]


@pytest.mark.asyncio
async def test_metered_client_with_event_hooks_switches_on_429(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key_1 = "fmp-metered-1"
    key_2 = "fmp-metered-2"
    _set_saved_keys(key_1, key_2)
    _install_redis(monkeypatch, _InMemoryRedis())

    seen_hooks: list[tuple[str, int]] = []

    async def on_response(response: httpx.Response) -> None:
        seen_hooks.append((response.request.headers["apikey"], response.status_code))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["apikey"] == key_1:
            return httpx.Response(429, json={"Error Message": "Limit Reach"})
        return _ok_quote(456.0)

    _install_transport(monkeypatch, handler)

    client = FMPClient(event_hooks={"response": [on_response]})
    try:
        data = await client.get_quote("AAPL")
    finally:
        await client.close()

    assert data == [{"symbol": "AAPL", "price": 456.0}]
    assert seen_hooks == [(key_1, 429), (key_2, 200)]


def test_unbooted_and_backup_only_env_match_existing_resolve_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(setup_env, "_at_start", None)
    monkeypatch.setenv("FMP_API_KEY", "env-single-key")
    assert dc_snapshot.resolve_fmp_api_key() == "env-single-key"

    monkeypatch.setattr(setup_env, "_at_start", {"FMP_API_KEY_2": "env-backup-only"})
    assert dc_snapshot.resolve_fmp_api_key() == ""


@pytest.mark.asyncio
async def test_every_key_spent_without_redis_still_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = ("fmp-end-1", "fmp-end-2", "fmp-end-3")
    _set_saved_keys(*keys)
    _install_redis(monkeypatch, None)
    sent_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_keys.append(request.headers["apikey"])
        return httpx.Response(429, json={"Error Message": "Limit Reach"})

    _install_transport(monkeypatch, handler)
    client = await fmp_pkg.get_fmp_client()
    with pytest.raises(FmpQuotaExhausted):
        await client.get_quote("AAPL")
    # Without the shared markers the first key is asked once more before giving up.
    assert sent_keys == [*keys, keys[0]]


@pytest.mark.asyncio
async def test_retiring_a_metered_client_leaves_a_request_on_its_replacement(monkeypatch: pytest.MonkeyPatch) -> None:
    key_1, key_2 = "fmp-pair-1", "fmp-pair-2"
    _set_saved_keys(key_1, key_2)
    _install_redis(monkeypatch, _InMemoryRedis())
    on_key_2, old_done = asyncio.Event(), asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["apikey"] == key_1:
            if request.url.params["symbol"] == "SPENT":
                return httpx.Response(429, json={"Error Message": "Limit Reach"})
            await on_key_2.wait()
            return _ok_quote(1.0)
        on_key_2.set()
        await old_done.wait()
        return _ok_quote(2.0)

    _install_transport(monkeypatch, handler)

    async with FMPClient(event_hooks={}) as client:
        slow = asyncio.create_task(client.get_quote("SLOW"))
        while not client._in_flight:
            await asyncio.sleep(0)
        spent = asyncio.create_task(client.get_quote("SPENT"))
        assert (await slow)[0]["price"] == 1.0
        assert client._client.is_closed
        (replacement,) = client._spawned_replacements
        assert not replacement._client.is_closed
        old_done.set()
        assert (await spent)[0]["price"] == 2.0
    assert replacement._client.is_closed
