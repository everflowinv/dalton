"""A full default thread pool must not hold up sign-in, nor quotes fill that pool."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import create_autospec

import pytest

from src.data_client.yfinance import data_source
from src.server.auth.jwt_bearer import _SigningKeys


@pytest.mark.asyncio
async def test_login_keys_refresh_while_the_default_pool_is_full(monkeypatch):
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    release = threading.Event()
    busy = loop.run_in_executor(None, release.wait, 30)
    keys = _SigningKeys(lambda: "https://login.example/jwks.json")
    monkeypatch.setattr(keys, "_fetch", create_autospec(keys._fetch, return_value={"k1": "key"}))
    try:
        assert await asyncio.wait_for(keys.get("k1"), timeout=3) == "key"
    finally:
        release.set()
        await busy


@pytest.mark.asyncio
async def test_a_long_watch_list_leaves_the_default_pool_free(monkeypatch):
    release = threading.Event()

    def slow(_api, _ref):
        release.wait(30)

    monkeypatch.setattr(
        data_source,
        "_fetch_single_snapshot",
        create_autospec(data_source._fetch_single_snapshot, side_effect=slow),
    )
    monkeypatch.setattr(
        data_source, "_pre_market_quotes", create_autospec(data_source._pre_market_quotes, return_value={})
    )
    symbols = [f"A{chr(65 + i // 26)}{chr(65 + i % 26)}" for i in range(60)]
    quotes = asyncio.create_task(data_source.YFinanceDataSource().get_snapshots(symbols))
    try:
        await asyncio.sleep(0.1)
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "free"), timeout=3) == "free"
    finally:
        release.set()
        await quotes
